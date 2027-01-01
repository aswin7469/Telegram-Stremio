"""Quick-scan writes: one read and one write per title instead of per file."""
from copy import deepcopy
from datetime import datetime

from Backend.logger import LOGGER


def _title_key(document: dict) -> tuple:
    for field in ("imdb_id", "tmdb_id", "kitsu_id"):
        if document.get(field):
            return document["media_type"], field, document[field]
    return document["media_type"], document.get("title"), document.get("release_year")


async def _merge(db, target: dict, incoming: dict, status: dict) -> None:
    for field in ("imdb_id", "tmdb_id", "kitsu_id"):
        if incoming.get(field) and not target.get(field):
            target[field] = incoming[field]
    if incoming.get("is_anime"):
        target["is_anime"] = True
    personal = db._is_personal_tmdb(incoming.get("tmdb_id"))
    if incoming["media_type"] == "movie":
        for quality in incoming["telegram"]:
            target["telegram"] = await db._apply_quality_update(
                target.get("telegram") or [], quality, personal, status)
        return
    for season in incoming["seasons"]:
        current = next((s for s in target["seasons"] if s["season_number"] == season["season_number"]), None)
        if current is None:
            current = {**season, "episodes": []}
            target["seasons"].append(current)
        for episode in season["episodes"]:
            match = next((e for e in current["episodes"]
                          if e["episode_number"] == episode["episode_number"]), None)
            absolute = episode.get("absolute_episode")
            if match is None and absolute is not None:
                match = next((e for e in current["episodes"] if e.get("absolute_episode") == absolute), None)
            if match is None:
                match = {**episode, "telegram": []}
                current["episodes"].append(match)
            if absolute is not None and not match.get("absolute_episode"):
                match["absolute_episode"] = absolute
            for quality in episode["telegram"]:
                match["telegram"] = await db._apply_quality_update(
                    match.get("telegram") or [], quality, personal, status)


async def _write_title(db, items: list) -> object:
    """Merge every file of one title and save the document once. Returns its id."""
    first = items[0][1]
    name = "movie" if first["media_type"] == "movie" else "tv"
    existing, storage_key, _ = await db._find_existing_media(
        name, first.get("imdb_id"), first.get("tmdb_id"), first.get("title"),
        first.get("release_year"), len(db.dbs) - 1, kitsu_id=first.get("kitsu_id"))
    target = existing or deepcopy(first)
    if existing is None:
        target["telegram" if name == "movie" else "seasons"] = []
        target["db_index"] = db.current_db_index
    for row, document in items:
        await _merge(db, target, document, row["status"])
    target["updated_on"] = datetime.utcnow()
    if existing is None:
        result = await db.dbs[f"storage_{db.current_db_index}"][name].insert_one(target)
        return result.inserted_id
    result = await db.dbs[storage_key][name].replace_one({"_id": existing["_id"]}, target)
    if not result.matched_count:
        raise RuntimeError("Title changed while it was being written")
    return existing["_id"]


async def _after_write(db, row: dict, media_id) -> None:
    #----- The same follow-ups insert_media runs for a single file
    info = row["metadata_info"]
    await db._close_requests(info)
    if info.get("match_review"):
        try:
            from Backend.helper.match_review import flag_after_insert
            await flag_after_insert(db, {**info, "file_name": row["name"]}, media_id)
        except Exception as e:
            LOGGER.warning(f"[QuickScan] Could not store review flag for msg {row['msg_id']}: {e}")


async def write_batch(manager, rows: list, committed) -> None:
    """Save prepared rows title by title, releasing the lock between titles so
    live ingestion is never held up for a whole batch."""
    if not rows:
        return
    from Backend.helper.database import mark_webdav_cache_stale
    from Backend.helper.quick_scan import existing_sources
    from Backend.pyrofork.plugins.receiver import db_lock

    db = manager._db
    groups: dict = {}
    for row in rows:
        try:
            media = await db._build_media_schema(
                row["metadata_info"], row["channel"], row["msg_id"], row["size"], row["name"], row["raw_size"])
            document = media.dict()
        except Exception as e:
            LOGGER.error(f"[QuickScan] Invalid metadata for msg {row['msg_id']}: {e}")
            row["status"]["failed"] = True
            await committed(row)
            continue
        groups.setdefault(_title_key(document), []).append((row, document))

    for items in groups.values():
        #----- Stop between titles; unwritten files are picked up again on resume
        if manager._cancel or manager._restart_requested:
            return
        saved = []
        async with db_lock, manager._db_lock:
            known = await existing_sources(db, items[0][0]["channel"], [r["msg_id"] for r, _ in items])
            fresh = []
            for row, document in items:
                if row["msg_id"] in known:
                    row["status"]["duplicate_skipped"] = True
                else:
                    fresh.append((row, document))
            if fresh:
                try:
                    media_id = await _write_title(db, fresh)
                    saved = [(row, media_id) for row, _ in fresh]
                except Exception as e:
                    #----- insert_media handles full storage databases and moving titles
                    LOGGER.warning(f"[QuickScan] Batch write failed, saving files one by one: {e}")
                    for row, _ in fresh:
                        row["status"].clear()
                        row["status"]["keep_files"] = True
                        media_id = await db.insert_media(
                            row["metadata_info"], row["channel"], row["msg_id"], row["size"],
                            row["name"], row["raw_size"], status=row["status"])
                        if not media_id:
                            row["status"]["failed"] = True
                mark_webdav_cache_stale()
        for row, media_id in saved:
            await _after_write(db, row, media_id)
        for row, _ in items:
            await committed(row)
