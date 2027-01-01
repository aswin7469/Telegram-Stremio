"""Quick Scan: every connected bot indexes its own ID ranges in parallel.

Ported from the CaitlinStream fork. Duplicate lookups are batched per range,
and nothing is sent to the skip channel, logged as skipped or deleted.
"""
import asyncio
from collections import deque

from pyrogram.enums import ChatMemberStatus
from pyrogram.errors import FloodWait

from Backend.helper.encrypt import encode_string
from Backend.helper.manual_add import has_raw_ref, stamp_caption_with_id
from Backend.helper.scan_batch import write_batch
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER

BATCH_SIZE = 200
MAX_EMPTY_BATCHES = 10
MAX_ID_CAP = 1_000_000
#----- Per bot, so throughput grows with the number of bots; no overall cap
LANES_PER_BOT = 2
FILES_PER_LANE = 32


async def existing_sources(db, channel: int, message_ids: list) -> set:
    """Message IDs already indexed, found with two queries per storage DB."""
    ids = set(message_ids)
    if not ids:
        return set()
    hashes = {await encode_string({"chat_id": channel, "msg_id": mid}): mid for mid in ids}
    found = set()
    for index in range(1, db.current_db_index + 1):
        storage = db.dbs.get(f"storage_{index}")
        if storage is None:
            continue
        for collection, prefix in (("movie", "telegram"), ("tv", "seasons.episodes.telegram")):
            query = {"$or": [
                {f"{prefix}.id": {"$in": list(hashes)}},
                {f"{prefix}.parts": {"$elemMatch": {"chat_id": channel, "msg_id": {"$in": list(ids)}}}},
            ]}
            async for document in storage[collection].find(query, {prefix: 1}):
                if collection == "movie":
                    qualities = document.get("telegram") or []
                else:
                    qualities = [q for season in document.get("seasons") or []
                                 for episode in season.get("episodes") or []
                                 for q in episode.get("telegram") or []]
                for quality in qualities:
                    if quality.get("id") in hashes:
                        found.add(hashes[quality["id"]])
                    for part in quality.get("parts") or []:
                        if part.get("chat_id") == channel and part.get("msg_id") in ids:
                            found.add(part["msg_id"])
    return found


async def _eligible_bots(chat_id: int) -> list:
    from Backend.pyrofork.bot import multi_clients

    async def eligible(client):
        try:
            member = await client.get_chat_member(chat_id, "me")
            if member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR):
                return client
        except Exception as exc:
            LOGGER.warning(f"[QuickScan] A bot cannot read {chat_id}: {type(exc).__name__}")
        return None

    #----- Negative ids are the userbot session, not a bot
    found = await asyncio.gather(*(eligible(c) for i, c in sorted(multi_clients.items()) if i >= 0))
    bots = [c for c in found if c is not None]
    if not bots:
        raise RuntimeError("No connected bot is an admin in this channel.")
    return bots


async def scan_channel(manager, chat_id: int, ch_key: str, first_id: int, last_id: int | None) -> bool:
    """Scan one channel. Returns False when stopped before the end."""
    state = manager.state
    bots = await _eligible_bots(chat_id)
    #----- Without a known last message the end is found by empty batches, which must run in order
    if last_id is None:
        bots = bots[:1]
    end = last_id + 1 if last_id is not None else MAX_ID_CAP
    channel = int(str(chat_id).replace("-100", ""))
    #----- Telegram limits caption edits, so each bot edits one at a time
    edit_locks = {id(bot): asyncio.Lock() for bot in bots}
    retry: deque = deque()
    done: dict = {}
    next_id, watermark, empty_streak = first_id, first_id, 0

    def stopped() -> bool:
        return manager._cancel or manager._restart_requested

    def reserve():
        nonlocal next_id
        if retry:
            return retry.popleft()
        if next_id >= end or (last_id is None and empty_streak >= MAX_EMPTY_BATCHES):
            return None
        bounds = (next_id, min(next_id + BATCH_SIZE, end))
        next_id = bounds[1]
        return bounds

    async def fetch(bot, bounds):
        failures = 0
        while not stopped():
            try:
                messages = await bot.get_messages(chat_id, list(range(*bounds)))
                messages = messages if isinstance(messages, list) else [messages]
                return [m for m in messages if m is not None and not m.empty]
            except FloodWait as e:
                LOGGER.info(f"[QuickScan] FloodWait {e.value}s")
                await manager.sleep_unless_stopped(e.value + 1)
            except Exception as e:
                failures += 1
                if failures >= 3:
                    LOGGER.error(f"[QuickScan] Could not fetch {bounds[0]}-{bounds[1] - 1}: {e}")
                    return None
                await manager.sleep_unless_stopped(failures)
        return None

    async def process(limit, bot, message, known):
        async with limit:
            await manager._online_gate.wait()
            if stopped():
                return None
            row = await manager._process_message(bot, message, chat_id, known_sources=known, prepare_only=True)
            if row is None:
                state["counters"]["processed"] += 1
            return row

    async def save(bot, rows, messages):
        counters = state["counters"]
        by_id = {m.id: m for m in messages}

        async def committed(row):
            status, message = row["status"], by_id[row["msg_id"]]
            counters["processed"] += 1
            if status.get("failed"):
                counters["errors"] += 1
            elif status.get("duplicate_skipped") or status.get("advanced_filter_skipped"):
                counters["skipped_dup"] += 1
            else:
                counters["indexed"] += 1
                if SettingsManager.current().cleanup_captions or has_raw_ref(message.caption):
                    async def stamp():
                        async with edit_locks[id(bot)]:
                            await stamp_caption_with_id(message, row["metadata_info"])

                    if not stopped():
                        await manager.until_stopped(stamp())

        await write_batch(manager, rows, committed)

    async def lane(bot):
        nonlocal watermark, empty_streak
        limit = asyncio.Semaphore(FILES_PER_LANE)
        while not stopped():
            await manager._online_gate.wait()
            bounds = reserve()
            if bounds is None:
                return
            messages = await manager.until_stopped(fetch(bot, bounds))
            if stopped():
                return
            if messages is None:
                #----- Hand the range to another bot and retire this one
                retry.append(bounds)
                return
            known = await existing_sources(
                manager._db, channel, [m.id for m in messages if m.video or m.document])
            rows = await manager.until_stopped(
                asyncio.gather(*(process(limit, bot, m, known) for m in messages)))
            if not stopped():
                await save(bot, [r for r in rows if r is not None], messages)
            if stopped():
                return  # the unfinished range is replayed on resume
            state["counters"]["total_found"] += len(messages)
            empty_streak = 0 if messages else empty_streak + 1
            done[bounds[0]] = bounds[1]
            #----- The saved cursor only moves over a gap-free run of finished ranges
            while watermark in done:
                watermark = done.pop(watermark)
            state["cursors"][ch_key] = state["current_id"] = watermark
            await manager._persist()

    LOGGER.info(f"[QuickScan] Scanning {chat_id} from id {first_id} with {len(bots)} bot(s)")
    #----- Without a known end the batches must stay in order, so only one lane
    lanes = LANES_PER_BOT if last_id is not None else 1
    tasks = [asyncio.create_task(lane(bot)) for bot in bots for _ in range(lanes)]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await manager._persist()
    if stopped():
        return False
    if retry:
        raise RuntimeError("Telegram history could not be fetched by any bot. Resume to retry.")
    return True
