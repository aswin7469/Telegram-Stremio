"""Persistent per-AUTH-channel live-ingestion switches."""

from datetime import datetime

from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER

_db = None
_disabled_channels: set[str] = set()


def _channel_id(value) -> str:
    return str(value or "").strip()


async def initialize(db) -> None:
    """Load persisted disabled channels after the tracking database is connected."""
    global _db, _disabled_channels
    _db = db
    doc = await db.dbs["tracking"]["ingestion_state"].find_one({"_id": "control"}) or {}
    _disabled_channels = {_channel_id(value) for value in doc.get("disabled_channels", []) if _channel_id(value)}


def live_ingestion_enabled(chat_id) -> bool:
    """Return whether live updates should be processed for an AUTH channel."""
    channel = _channel_id(chat_id)
    if channel not in {_channel_id(value) for value in SettingsManager.current().auth_channels}:
        return True
    return channel not in _disabled_channels


async def channel_status() -> dict:
    settings = SettingsManager.current()
    titles = settings.channel_titles or {}
    return {
        "channels": [
            {
                "channel": _channel_id(channel),
                "title": str(titles.get(_channel_id(channel)) or _channel_id(channel)),
                "enabled": _channel_id(channel) not in _disabled_channels,
            }
            for channel in settings.auth_channels
        ]
    }


async def set_channel_enabled(channel, enabled: bool) -> dict:
    global _disabled_channels
    channel = _channel_id(channel)
    authorized = {_channel_id(value) for value in SettingsManager.current().auth_channels}
    if channel not in authorized:
        raise ValueError("Select an AUTH channel.")
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false.")
    if _db is None:
        raise RuntimeError("Channel ingestion settings are not initialized.")

    disabled = set(_disabled_channels)
    if enabled:
        disabled.discard(channel)
    else:
        disabled.add(channel)
    await _db.dbs["tracking"]["ingestion_state"].update_one(
        {"_id": "control"},
        {"$set": {"disabled_channels": sorted(disabled)}},
        upsert=True,
    )
    _disabled_channels = disabled
    return await channel_status()


async def record_message_progress(channel_id, message_id: int) -> None:
    """Persist the highest live-ingestion message ID completed for an AUTH channel."""
    if _db is None:
        return
    channel = _channel_id(channel_id).replace("-100", "")
    try:
        await _db.dbs["tracking"]["live_ingestion_progress"].update_one(
            {"_id": channel},
            {"$max": {"last_message_id": int(message_id)},
             "$set": {"updated_at": datetime.utcnow()}},
            upsert=True,
        )
    except Exception as exc:
        LOGGER.warning("[LiveIngestion] Could not save progress for %s/%s: %s", channel, message_id, exc)


async def begin_live_ingestion_recovery() -> None:
    """Snapshot each saved cursor before Telegram clients start receiving new updates."""
    if _db is None:
        return
    collection = _db.dbs["tracking"]["live_ingestion_progress"]
    async for doc in collection.find({}):
        if doc.get("recovery_active"):
            continue
        await collection.update_one(
            {"_id": doc["_id"]},
            {"$set": {
                "recovery_cursor": int(doc.get("last_message_id") or 0),
                "recovery_active": True,
            }},
        )


async def _record_recovery_progress(channel: str, message_id: int) -> None:
    if _db is None:
        return
    key = _channel_id(channel).replace("-100", "")
    await _db.dbs["tracking"]["live_ingestion_progress"].update_one(
        {"_id": key},
        {"$max": {"recovery_cursor": int(message_id)},
         "$set": {"recovery_active": True, "updated_at": datetime.utcnow()}},
        upsert=True,
    )


async def recover_live_ingestion(history_client, processing_client=None) -> None:
    """Catch up AUTH-channel media using a user session for history reads."""
    if _db is None or history_client is None:
        return
    from Backend.helper.scan_manager import ScanManager
    recovery = ScanManager()
    recovery.bind_db(_db)
    recovery.state = recovery._blank_state()
    collection = _db.dbs["tracking"]["live_ingestion_progress"]

    for raw_channel in SettingsManager.current().auth_channels:
        channel = _channel_id(raw_channel)
        if not channel:
            continue
        key = channel.replace("-100", "")
        try:
            latest = 0
            chat_id = int(channel) if channel.lstrip("-").isdigit() else channel
            async for item in history_client.get_chat_history(chat_id, limit=1):
                latest = int(getattr(item, "id", 0) or 0)
                break
            if latest <= 0:
                continue

            progress = await collection.find_one({"_id": key})
            if not progress:
                # First boot with this feature: start tracking from the current tail
                # rather than unexpectedly importing the entire historical channel.
                await record_message_progress(channel, latest)
                continue

            cursor = int(progress.get("recovery_cursor", progress.get("last_message_id", 0)) or 0)
            if latest > cursor:
                LOGGER.info("[LiveIngestion] Recovering %s missed message IDs %s-%s", channel, cursor + 1, latest)
                for first in range(cursor + 1, latest + 1, 100):
                    ids = list(range(first, min(first + 100, latest + 1)))
                    messages = await history_client.get_messages(chat_id, ids)
                    if not isinstance(messages, list):
                        messages = [messages]
                    for message in sorted(
                        (m for m in messages if m is not None and not getattr(m, "empty", False)),
                        key=lambda m: int(m.id),
                    ):
                        await recovery._handle_message(processing_client or history_client, message, chat_id)
                        await _record_recovery_progress(channel, int(message.id))
                    # Deleted / inaccessible message IDs are also passed by the cursor.
                    await _record_recovery_progress(channel, ids[-1])

            # Keep any newer IDs processed by live handlers while recovery ran.
            await collection.update_one(
                {"_id": key},
                {"$max": {"last_message_id": latest},
                 "$unset": {"recovery_cursor": "", "recovery_active": ""},
                 "$set": {"updated_at": datetime.utcnow()}},
            )
        except Exception as exc:
            LOGGER.warning("[LiveIngestion] Recovery failed for channel %s: %s", channel, exc)
