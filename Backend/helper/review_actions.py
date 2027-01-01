"""Approve / Decline from the owner's title-review message."""
from Backend import db
from Backend.helper.encrypt import decode_string
from Backend.helper.match_review import is_flagged, media_files, review_files
from Backend.helper.skip_channel import route_to_skip_channel
from Backend.logger import LOGGER

#----- The flag records at most this many file names
_FILE_RECORD_LIMIT = 25


def _declined_files(doc: dict) -> list:
    """The files the flag is about; every file when that cannot be told apart."""
    recorded = (doc.get("needs_review") or {}).get("files") or []
    flagged = review_files(doc)
    return flagged if flagged and len(recorded) < _FILE_RECORD_LIMIT else media_files(doc)


async def approve(media_type: str, tmdb_id: int, db_index: int) -> str:
    from Backend.fastapi.routes.api_routes import clear_media_review_api

    doc = await db.get_document(media_type, tmdb_id, db_index)
    if not is_flagged(doc):
        return "Already handled."
    await clear_media_review_api(tmdb_id, db_index, media_type)
    return "✅ Approved"


async def decline(client, media_type: str, tmdb_id: int, db_index: int) -> str:
    """Copy the flagged files to the skip channel, then drop them from the title.
    A file that cannot be fetched stays in the library so nothing is lost."""
    doc = await db.get_document(media_type, tmdb_id, db_index)
    if not is_flagged(doc):
        return "Already handled."
    reason = {"code": "review_declined", "detail": f"Not '{doc.get('title')}' ({doc.get('release_year')})"}
    moved = failed = 0
    for file in _declined_files(doc):
        try:
            data = await decode_string(file["id"])
            messages = []
            for part in data.get("parts") or [data]:
                chat_id = int(f"-100{str(part.get('chat_id') or data['chat_id']).replace('-100', '')}")
                message = await client.get_messages(chat_id, int(part["msg_id"]))
                if not message or message.empty:
                    raise ValueError("source message is gone")
                messages.append(message)
            for message in messages:
                await route_to_skip_channel(client, message, reason, source="Title Review")
            #----- delete_file=False: skip routing decides about the original message
            await db.delete_media_by_stream_id(file["id"])
            moved += 1
        except Exception as e:
            failed += 1
            LOGGER.warning(f"[REVIEW] could not decline '{file.get('name')}': {e}")
    if failed:
        return f"⚠️ {moved} moved, {failed} failed"
    return f"❌ Declined, {moved} file(s) skipped"
