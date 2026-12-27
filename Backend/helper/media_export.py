"""Background export of indexed Telegram media with persistent incremental history."""
import asyncio
import re
from datetime import datetime, timezone
from typing import Any

from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait

from Backend import db
from Backend.logger import LOGGER
from Backend.helper.encrypt import decode_string
from Backend.helper.resolution_policy import RESOLUTIONS
import Backend.pyrofork.bot as botmod


CATEGORIES = (*RESOLUTIONS, "unknown")

#----- Quality labels meaning "no resolution detected" (ingestion stores "HD" as the fallback)
_UNKNOWN_QUALITY = re.compile(r"^\s*(?:(?:hd|unknown|n/a|none)(?![a-z0-9]).*)?$", re.I)
_KNOWN_QUALITY = re.compile(r"(?<![a-z0-9])(?:(?:360|480|720|1080|1440|2160)[pi]|4k|uhd)(?![a-z0-9])", re.I)

_state: dict[str, Any] = {
    "running": False, "status": "idle", "mode": "", "destination": None,
    "channel_index": 0, "channel_count": 0, "channel_types": [],
    "total": 0, "done": 0, "sent": 0, "failed": 0, "skipped": 0,
    "already_exported": 0, "current": "", "errors": [], "task": None,
}
_cancel = False
_pause_event: asyncio.Event | None = None
_activity_event = asyncio.Event()
_activity_event.set()
_activity_pause_requested = False
_manual_pause_requested = False
_history_index_ready = False


def set_activity_paused(paused: bool) -> None:
    global _activity_pause_requested
    paused = bool(paused)
    changed = paused != _activity_pause_requested
    _activity_pause_requested = paused
    if _activity_pause_requested:
        _activity_event.clear()
    else:
        _activity_event.set()
    if _state.get("running"):
        _state["status"] = "paused" if (_activity_pause_requested or _manual_pause_requested) else "running"
    if changed and _state.get("running"):
        try:
            from Backend.helper import log_channel
            log_channel.log_task("pause" if paused else "resume", "Media Export", [
                ("ℹ️", "Reason", "Viewer online" if paused else "Five-minute offline window elapsed"),
            ], emoji="📤")
        except Exception:
            pass


async def _wait_for_export_resume() -> None:
    if _pause_event is not None:
        await _pause_event.wait()
    await _activity_event.wait()


def status() -> dict:
    return {k: v for k, v in _state.items() if k != "task"}


def _history():
    return db.dbs["tracking"]["media_export_history"]


def _channels_col():
    return db.dbs["tracking"]["media_export_channels"]


def _marks_col():
    return db.dbs["tracking"]["media_export_marks"]


def _full_chat_id(value) -> int:
    raw = str(value).strip()
    if raw.startswith("-100"):
        return int(raw)
    raw = raw.lstrip("-")
    return int(f"-100{raw}")


def _history_id(destination: int, chat_id: int, msg_id: int) -> str:
    return f"{int(destination)}:{int(chat_id)}:{int(msg_id)}"


async def _quality_refs(quality: dict) -> list[dict]:
    parts = quality.get("parts")
    if parts:
        return [p for p in parts if p.get("chat_id") is not None and p.get("msg_id") is not None]
    encoded = quality.get("id")
    if not encoded:
        return []
    try:
        decoded = await decode_string(encoded)
        if isinstance(decoded, dict) and decoded.get("parts"):
            return [p for p in decoded["parts"] if p.get("chat_id") is not None and p.get("msg_id") is not None]
        if isinstance(decoded, dict) and decoded.get("chat_id") is not None and decoded.get("msg_id") is not None:
            return [decoded]
    except Exception as exc:
        LOGGER.warning("[Export] Could not decode media reference: %s", exc)
    return []


def _category_filter(media_type: str, types: set[str]) -> dict | None:
    """Export all title types, then filter individual file variants by resolution."""
    return {}


def _quality_resolution(quality: dict) -> str:
    """The export category of one file: a resolution, "other" or "unknown"."""
    from Backend.helper.resolution_policy import source_resolution
    quality = quality or {}
    label = str(quality.get("quality") or quality.get("resolution") or "").strip()
    detected = source_resolution(label, quality.get("name"))
    if detected:
        return detected if detected in RESOLUTIONS else "other"
    return "unknown" if _UNKNOWN_QUALITY.match(label) else "other"


def _storage_collections() -> list:
    indices = sorted(
        int(key.split("_", 1)[1]) for key in db.dbs
        if key.startswith("storage_") and key.split("_", 1)[1].isdigit()
    )
    return [db.dbs[f"storage_{i}"] for i in indices]


async def count_titles(category: str) -> int:
    """Number of titles (movie / series documents) in a category across all storage DBs."""
    total = 0
    for storage in _storage_collections():
        for collection_name, media_type in (("movie", "movie"), ("tv", "tv")):
            flt = _category_filter(media_type, {category})
            if flt is None:
                continue
            resolution_match = {"$or": [
                {"telegram.quality": category}, {"telegram.resolution": category},
                {"seasons.episodes.telegram.quality": category},
                {"seasons.episodes.telegram.resolution": category},
            ]}
            if category in ("other", "unknown"):
                if category == "unknown":
                    file_match = {"quality": {"$in": [None, _UNKNOWN_QUALITY]}}
                else:
                    file_match = {"quality": {"$nin": [None, _UNKNOWN_QUALITY, _KNOWN_QUALITY]}}
                if media_type == "movie":
                    resolution_match = {"telegram": {"$elemMatch": file_match}}
                else:
                    resolution_match = {"seasons": {"$elemMatch": {"episodes": {"$elemMatch": {
                        "telegram": {"$elemMatch": file_match}}}}}}
            try:
                total += await storage[collection_name].count_documents({**flt, **resolution_match})
            except Exception as exc:
                LOGGER.warning("[Export] Could not count %s titles in %s: %s", category, collection_name, exc)
    return total


async def _iter_job_batches(types: set[str]):
    """Yield media jobs incrementally using adaptive, keyset-paginated reads.

    Only titles in the requested categories are read: ``anime`` (any title
    flagged ``is_anime``), ``movies`` (non-anime movies) and ``series``
    (non-anime TV).

    Unlike a full-library collector, this never materializes the entire catalog
    or leaves a Mongo cursor idle while Telegram work is happening. Each page is
    fetched with a fresh query, processed, exported, and only then is the next
    page requested. Slow/failed reads shrink the page; consistently fast reads
    grow it within safe bounds.
    """
    seen: set[tuple[int, int]] = set()
    storage_indices = sorted(
        int(key.split("_", 1)[1]) for key in db.dbs
        if key.startswith("storage_") and key.split("_", 1)[1].isdigit()
    )
    projection = {
        "title": 1, "title_english": 1, "year": 1, "release_year": 1, "imdb_id": 1, "tmdb_id": 1, "tvdb_id": 1, "kitsu_id": 1,
        "telegram": 1, "is_anime": 1,
        "seasons.season_number": 1,
        "seasons.episodes.episode_number": 1,
        "seasons.episodes.title": 1,
        "seasons.episodes.telegram": 1,
    }
    min_batch, max_batch = 5, 200
    for db_index in storage_indices:
        storage = db.dbs[f"storage_{db_index}"]
        for collection_name, media_type in (("movie", "movie"), ("tv", "tv")):
            base_filter = _category_filter(media_type, types)
            if base_filter is None:
                continue
            collection = storage[collection_name]
            last_id = None
            batch_size = 50
            while True:
                if _cancel:
                    return
                await _wait_for_export_resume()
                if _cancel:
                    return
                query = {**base_filter, **({"_id": {"$gt": last_id}} if last_id is not None else {})}
                started = asyncio.get_running_loop().time()
                try:
                    documents = await collection.find(query, projection).sort("_id", 1).limit(batch_size).to_list(length=batch_size)
                except Exception as exc:
                    smaller = max(min_batch, batch_size // 2)
                    LOGGER.warning(
                        "[Export] Read page failed for %s/storage_%s (batch=%s); retrying at %s: %s",
                        collection_name, db_index, batch_size, smaller, exc,
                    )
                    if batch_size <= min_batch:
                        raise RuntimeError(
                            f"MongoDB read failed for {collection_name} in storage_{db_index} "
                            f"even at minimum batch size {min_batch}: {exc}"
                        ) from exc
                    batch_size = smaller
                    await asyncio.sleep(1)
                    continue
                elapsed = asyncio.get_running_loop().time() - started
                if not documents:
                    break
                last_id = documents[-1]["_id"]
                jobs: list[dict] = []
                for doc in documents:
                    meta = {
                        "imdb_id": doc.get("imdb_id"), "tmdb_id": doc.get("tmdb_id"),
                        "tvdb_id": doc.get("tvdb_id"), "kitsu_id": doc.get("kitsu_id"),
                        "release_year": doc.get("year") or doc.get("release_year"),
                        "media_type": "anime" if doc.get("is_anime") else media_type,
                        "title": doc.get("title") or doc.get("title_english") or "",
                    }
                    if media_type == "movie":
                        quality_rows = [(q, meta) for q in doc.get("telegram") or []]
                    else:
                        quality_rows = []
                        for season in doc.get("seasons") or []:
                            for episode in season.get("episodes") or []:
                                episode_meta = {
                                    **meta,
                                    "season_number": season.get("season_number"),
                                    "episode_number": episode.get("episode_number"),
                                    "episode_title": episode.get("title"),
                                }
                                quality_rows.extend((q, episode_meta) for q in episode.get("telegram") or [])
                    for quality, info in quality_rows:
                        if _quality_resolution(quality) not in types:
                            continue
                        for part in await _quality_refs(quality):
                            try:
                                chat_id = _full_chat_id(part.get("chat_id"))
                                msg_id = int(part.get("msg_id"))
                            except (TypeError, ValueError):
                                continue
                            key = (chat_id, msg_id)
                            if key in seen:
                                continue
                            seen.add(key)
                            jobs.append({"chat_id": chat_id, "msg_id": msg_id, "metadata": info})
                if jobs:
                    yield jobs
                # Adaptive page sizing: keep individual Mongo reads short and
                # avoid over-fetching when Atlas is under pressure.
                if elapsed < 1.0:
                    batch_size = min(max_batch, max(batch_size + 10, int(batch_size * 1.5)))
                elif elapsed > 5.0:
                    batch_size = max(min_batch, batch_size // 2)
                await asyncio.sleep(0)


async def _unexported_jobs(jobs: list[dict], destination: int) -> tuple[list[dict], int]:
    """Filter successful exports only; failed/incomplete items remain eligible for retry."""
    history = _history()
    already: set[str] = set()
    keys = [_history_id(destination, j["chat_id"], j["msg_id"]) for j in jobs]
    for offset in range(0, len(keys), 500):
        batch = keys[offset:offset + 500]
        if batch:
            cursor = history.find({"_id": {"$in": batch}, "status": "sent"}, {"_id": 1})
            # Motor/PyMongo async cursors must be consumed with async for;
            # passing an async generator to set.update() raises
            # TypeError: 'async_generator' object is not iterable.
            async for doc in cursor:
                already.add(doc["_id"])
    pending = [job for job, key in zip(jobs, keys) if key not in already]
    return pending, len(already)


async def _record_result(destination: int, job: dict, *, sent: bool, destination_message_id=None, error=""):
    now = datetime.now(timezone.utc)
    key = _history_id(destination, job["chat_id"], job["msg_id"])
    # A failed full re-export must not erase an earlier successful export record.
    if not sent:
        previous = await _history().find_one({"_id": key, "status": "sent"}, {"_id": 1})
        if previous:
            return
    update = {
        "destination": int(destination), "source_chat_id": int(job["chat_id"]),
        "source_message_id": int(job["msg_id"]), "status": "sent" if sent else "failed",
        "updated_at": now, "last_error": "" if sent else str(error)[:500],
    }
    if sent:
        update["exported_at"] = now
        if destination_message_id is not None:
            update["destination_message_id"] = int(destination_message_id)
    await _history().update_one({"_id": key}, {"$set": update, "$setOnInsert": {"created_at": now}}, upsert=True)


async def _export_worker(client, client_index: int, all_clients: list, queue: asyncio.Queue, destination: int, cleanup: bool, mode: str):
    from Backend.helper.manual_add import build_cleanup_caption
    while True:
        if _cancel:
            return
        await _wait_for_export_resume()
        if _cancel:
            return
        job = await queue.get()
        if job is None:
            queue.task_done()
            return
        # A pause requested while waiting for a job takes effect before the next send.
        await _wait_for_export_resume()
        if _cancel:
            queue.task_done()
            return
        try:
            _state["current"] = f"{job['metadata'].get('title') or 'Media'} · message {job['msg_id']}"
            ordered_clients = [(client_index, client)] + [(idx, other) for idx, other in all_clients if other is not client]
            last_error = None
            for worker_id, worker in ordered_clients:
                try:
                    kwargs = {"chat_id": destination, "from_chat_id": job["chat_id"], "message_id": job["msg_id"]}
                    if cleanup:
                        source = await worker.get_messages(job["chat_id"], job["msg_id"])
                        if not source or getattr(source, "empty", False):
                            raise RuntimeError("Source message is unavailable to this bot")
                        caption = build_cleanup_caption(source, job["metadata"])
                        if caption:
                            kwargs["caption"] = caption
                            kwargs["parse_mode"] = ParseMode.HTML
                    try:
                        copied = await worker.copy_message(**kwargs)
                    except FloodWait as wait:
                        await asyncio.sleep(int(getattr(wait, "value", 5) or 5) + 1)
                        copied = await worker.copy_message(**kwargs)
                    _state["sent"] += 1
                    try:
                        await _record_result(destination, job, sent=True,
                                             destination_message_id=getattr(copied, "id", None))
                    except Exception as history_exc:
                        # Telegram accepted the copy; never try another bot and create a duplicate.
                        LOGGER.error("[Export] Sent %s/%s but could not persist its history: %s",
                                     job["chat_id"], job["msg_id"], history_exc)
                        if len(_state["errors"]) < 100:
                            _state["errors"].append({"message_id": job["msg_id"],
                                                     "error": "Sent, but export history could not be saved: " + str(history_exc)[:220]})
                    last_error = None
                    break
                except Exception as exc:
                    last_error = exc
                    LOGGER.debug("[Export] Bot %s could not export %s/%s: %s", worker_id, job["chat_id"], job["msg_id"], exc)
            if last_error is not None:
                await _record_result(destination, job, sent=False, error=last_error)
                raise last_error
        except Exception as exc:
            _state["failed"] += 1
            if len(_state["errors"]) < 100:
                _state["errors"].append({"message_id": job["msg_id"], "error": str(exc)[:300]})
            LOGGER.warning("[Export] All available bots failed to export %s/%s: %s", job["chat_id"], job["msg_id"], exc)
        finally:
            _state["done"] += 1
            queue.task_done()
            await asyncio.sleep(0.35)


async def _export_channel(clients: list, destination: int, types: set[str], cleanup: bool, mode: str) -> None:
    """Export every selected-category title to one destination channel."""
    async for page_jobs in _iter_job_batches(types):
        if _cancel:
            break
        await _wait_for_export_resume()
        if _cancel:
            break
        if mode == "full":
            jobs, already = page_jobs, 0
        else:
            jobs, already = await _unexported_jobs(page_jobs, destination)
        _state["already_exported"] += already
        _state["skipped"] += already
        _state["total"] += len(jobs)
        if not jobs:
            continue
        queues = [asyncio.Queue() for _ in clients]
        for n, job in enumerate(jobs):
            await queues[n % len(queues)].put(job)
        workers = []
        for (idx, client), queue in zip(clients, queues):
            await queue.put(None)
            workers.append(asyncio.create_task(
                _export_worker(client, idx, clients, queue, destination, cleanup, mode)
            ))
        await asyncio.gather(*workers)


async def _mark(destination: int, category: str, **fields) -> None:
    """Persist the per-channel, per-category export marker (never raises)."""
    try:
        await _marks_col().update_one(
            {"_id": f"{int(destination)}:{category}"},
            {"$set": {"destination": int(destination), "category": category, **fields}},
            upsert=True,
        )
    except Exception as exc:
        LOGGER.warning("[Export] Could not save %s marker for %s: %s", category, destination, exc)


async def _run_export(channels: list[dict], cleanup: bool, mode: str):
    """Process the configured channels strictly one at a time."""
    global _cancel
    current_dest, current_types = None, set()
    try:
        clients = [(idx, client) for idx, client in sorted(botmod.multi_clients.items()) if client is not None]
        if not clients:
            raise RuntimeError("No connected bot clients are available.")
        _state["channel_count"] = len(channels)
        for position, channel in enumerate(channels, start=1):
            if _cancel:
                break
            await _wait_for_export_resume()
            current_dest, current_types = int(channel["id"]), set(channel["types"])
            _state.update({"destination": current_dest, "channel_index": position,
                           "channel_types": sorted(current_types),
                           "current": f"Counting titles for {channel.get('title') or current_dest}…"})
            # Snapshot how many titles exist right now; a later Sync compares against it.
            started = datetime.now(timezone.utc)
            for category in current_types:
                await _mark(current_dest, category, status="running", mode=mode,
                            total_titles=await count_titles(category),
                            started_at=started, finished_at=None, failed=0)
            failed_before = _state["failed"]
            await _export_channel(clients, current_dest, current_types, cleanup, mode)
            finished = datetime.now(timezone.utc)
            if _cancel:
                for category in current_types:
                    await _mark(current_dest, category, status="cancelled", finished_at=finished)
                break
            for category in current_types:
                await _mark(current_dest, category, status="completed", finished_at=finished,
                            failed=_state["failed"] - failed_before)
            current_dest = None
        if _cancel:
            _state["status"] = "cancelled"
        elif _pause_event is not None and not _pause_event.is_set():
            _state["status"] = "paused"
        else:
            _state["status"] = "completed"
    except Exception as exc:
        _state["status"] = "error"
        _state["error"] = str(exc)
        if current_dest is not None:
            for category in current_types:
                await _mark(current_dest, category, status="error",
                            finished_at=datetime.now(timezone.utc), last_error=str(exc)[:300])
        LOGGER.exception("[Export] Export task failed")
    finally:
        _state["running"] = False
        _state["current"] = ""
        try:
            from Backend.helper import log_channel
            event = "cancel" if _state.get("status") == "cancelled" else "finish" if _state.get("status") == "completed" else "error" if _state.get("status") == "error" else "pause"
            log_channel.log_task(event, "Media Export", [
                ("📤", "Exported", _state.get("sent", 0)),
                ("⚠️", "Failed", _state.get("failed", 0)),
            ], emoji="📤")
        except Exception:
            pass
        if _activity_pause_requested:
            _activity_event.clear()
        else:
            _activity_event.set()


async def start(cleanup: bool, mode: str = "incremental") -> dict:
    global _cancel, _pause_event, _manual_pause_requested
    if _state["running"]:
        raise RuntimeError("An export is already running.")
    if mode not in {"incremental", "full"}:
        raise RuntimeError("Invalid export mode.")
    channels = [c for c in await list_channels() if c["types"]]
    if not channels:
        raise RuntimeError("Add a destination channel and select Anime, Movies or Series on it first.")
    _cancel = False
    _pause_event = asyncio.Event()
    _pause_event.set()
    _manual_pause_requested = False
    _state.update({"running": True, "status": "paused" if _activity_pause_requested else "running", "mode": mode, "destination": None,
                   "channel_index": 0, "channel_count": len(channels), "channel_types": [],
                   "total": 0, "done": 0, "sent": 0, "failed": 0, "skipped": 0,
                   "already_exported": 0, "current": "Preparing media list…", "errors": [], "error": ""})
    _state["task"] = asyncio.create_task(_run_export(channels, cleanup, mode))
    try:
        from Backend.helper import log_channel
        log_channel.log_task("start", "Media Export", [
            ("📤", "Channels", len(channels)),
            ("⚙️", "Mode", mode),
        ], emoji="📤")
    except Exception:
        pass
    return {"status": "started", "mode": mode, "channels": len(channels)}


async def pause() -> dict:
    global _manual_pause_requested
    if not _state.get("running") or _state.get("status") not in {"running", "paused"}:
        raise RuntimeError("There is no active export to pause.")
    _manual_pause_requested = True
    if _pause_event is not None and _pause_event.is_set():
        _pause_event.clear()
    _state["status"] = "paused"
    _state["current"] = "Paused — the current file may finish before workers stop."
    try:
        from Backend.helper import log_channel
        log_channel.log_task("pause", "Media Export", emoji="📤")
    except Exception:
        pass
    return {"status": "paused"}


async def resume() -> dict:
    global _manual_pause_requested
    if not _state.get("running") or _state.get("status") != "paused":
        raise RuntimeError("There is no paused export to resume.")
    _manual_pause_requested = False
    if _pause_event is not None:
        _pause_event.set()
    _state["status"] = "paused" if _activity_pause_requested else "running"
    _state["current"] = "Waiting for viewers to leave…" if _activity_pause_requested else "Resuming export…"
    try:
        from Backend.helper import log_channel
        log_channel.log_task("resume", "Media Export", emoji="📤")
    except Exception:
        pass
    return {"status": _state["status"]}


async def cancel() -> dict:
    global _cancel
    if not _state.get("running"):
        raise RuntimeError("There is no active export to cancel.")
    _cancel = True
    if _pause_event is not None:
        _pause_event.set()
    _activity_event.set()
    _state["status"] = "cancelling"
    _state["current"] = "Cancelling after any in-flight Telegram send finishes…"
    try:
        from Backend.helper import log_channel
        log_channel.log_task("cancel", "Media Export", emoji="📤")
    except Exception:
        pass
    return {"status": "cancelling"}


async def history_summary(destination: int) -> dict:
    global _history_index_ready
    collection = _history()
    if not _history_index_ready:
        await collection.create_index([("destination", 1), ("status", 1)])
        _history_index_ready = True
    query = {"destination": int(destination), "status": "sent"}
    count = await collection.count_documents(query)
    latest = await collection.find_one(query, sort=[("exported_at", -1)])
    return {"exported_count": count, "last_exported_at": latest.get("exported_at") if latest else None}


# ───────────────────────── Destination channel configuration ─────────────────────────

def normalize_channel_id(raw) -> int | None:
    """Accept -100123…, 123… or a pasted t.me/c/123… link; return the full -100 id."""
    import re
    text = str(raw or "").strip()
    match = re.search(r"-100\d+", text) or re.search(r"t\.me/c/(\d+)", text)
    if match:
        text = match.group(1) if match.lastindex else match.group(0)
    if not text.lstrip("-").isdigit() or text in {"", "-"}:
        return None
    return _full_chat_id(text)


async def _resolve_title(destination: int) -> str:
    candidates = [c for _, c in sorted(botmod.multi_clients.items()) if c is not None]
    userbot = getattr(botmod, "Userbot", None)
    if userbot is not None:
        candidates.append(userbot)
    for client in candidates[:3]:
        try:
            chat = await asyncio.wait_for(client.get_chat(destination), timeout=6)
            title = getattr(chat, "title", None)
            if title:
                return str(title)
        except Exception:
            continue
    return ""


async def list_channels() -> list[dict]:
    """Saved destination channels in display order: [{id, title, anime, movies, series, types}]."""
    col = _channels_col()
    docs = await col.find({}).sort("order", 1).to_list(length=200)
    if not docs:
        # One-time carry-over of the legacy destination; include every known resolution.
        try:
            from Backend.helper.settings_manager import SettingsManager
            legacy = normalize_channel_id(SettingsManager.current().to_dict().get("export_channel_id"))
        except Exception:
            legacy = None
        if legacy is not None:
            await col.update_one({"_id": str(legacy)}, {"$setOnInsert": {
                "order": 0, "title": "", **{r: True for r in RESOLUTIONS}}}, upsert=True)
            docs = await col.find({}).sort("order", 1).to_list(length=200)
    out = []
    for doc in docs:
        # Legacy category fields are migrated to all resolutions once.
        #----- Channels saved before "unknown" existed had those files under "other"
        doc.setdefault("unknown", bool(doc.get("other")))
        enabled = [r for r in CATEGORIES if doc.get(r)]
        if not enabled and any(doc.get(k) for k in ("anime", "movies", "series")):
            enabled = list(CATEGORIES)
            await col.update_one({"_id": doc["_id"]}, {"$set": {r: True for r in CATEGORIES},
                                                        "$unset": {"anime": "", "movies": "", "series": ""}})
        item = {"id": str(doc["_id"]), "title": doc.get("title") or "",
                **{r: r in enabled for r in CATEGORIES}}
        item["types"] = [c for c in CATEGORIES if item[c]]
        out.append(item)
    return out


async def save_channels(items: list) -> list[dict]:
    """Replace the saved channel list. Each item: {id, resolutions}."""
    if _state.get("running"):
        raise RuntimeError("Wait for the running export to finish before changing channels.")
    existing = {c["id"]: c for c in await list_channels()}
    cleaned: list[dict] = []
    seen: set[str] = set()
    for item in items or []:
        dest = normalize_channel_id((item or {}).get("id"))
        if dest is None:
            raise RuntimeError(f"'{(item or {}).get('id')}' is not a valid channel ID.")
        if str(dest) in seen:
            continue
        seen.add(str(dest))
        selected = item.get("resolutions")
        if selected is None:
            selected = [r for r in CATEGORIES if item.get(r)]
        selected = [r for r in selected if r in CATEGORIES] if isinstance(selected, list) else []
        cleaned.append({"id": str(dest), "title": (existing.get(str(dest)) or {}).get("title", ""),
                        **{r: r in selected for r in CATEGORIES}})
    col = _channels_col()
    keep = [c["id"] for c in cleaned]
    await col.delete_many({"_id": {"$nin": keep}})
    for order, channel in enumerate(cleaned):
        if not channel["title"]:
            channel["title"] = await _resolve_title(int(channel["id"]))
        await col.update_one({"_id": channel["id"]}, {"$set": {
            "order": order, "title": channel["title"],
            **{c: channel[c] for c in CATEGORIES}}}, upsert=True)
    return await list_channels()


async def overview() -> dict:
    """Channels with their per-category markers, history counts and live title totals."""
    channels = await list_channels()
    totals = {c: await count_titles(c) for c in CATEGORIES}
    running = bool(_state.get("running"))
    for channel in channels:
        dest = int(channel["id"])
        marks = {}
        async for doc in _marks_col().find({"destination": dest}):
            status = doc.get("status")
            if status == "running" and not running:
                status = "interrupted"
            marks[doc["category"]] = {
                "status": status, "total_titles": doc.get("total_titles", 0),
                "failed": doc.get("failed", 0), "mode": doc.get("mode", ""),
                "started_at": doc.get("started_at"), "finished_at": doc.get("finished_at"),
            }
        channel["marks"] = marks
        try:
            channel["history"] = await history_summary(dest)
        except Exception:
            channel["history"] = {"exported_count": 0, "last_exported_at": None}
    return {"channels": channels, "totals": totals}
