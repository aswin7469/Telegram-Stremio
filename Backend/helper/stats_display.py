"""Figures for the /stats bot command."""
import time

_CACHE = None
_CACHE_AT = 0.0
CACHE_SECONDS = 600


def _text_size_bytes() -> dict:
    """Bytes from a stored label like "2.15GB" (1024-based), for files saved
    before size_bytes was recorded. Anything unreadable counts as 0."""
    return {"$let": {
        "vars": {"found": {"$regexFind": {
            "input": {"$convert": {"input": "$files.size", "to": "string", "onError": "", "onNull": ""}},
            "regex": r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?)i?B\s*$", "options": "i"}}},
        "in": {"$cond": [{"$eq": ["$$found", None]}, 0, {"$toLong": {"$multiply": [
            {"$convert": {"input": {"$arrayElemAt": ["$$found.captures", 0]}, "to": "double", "onError": 0}},
            {"$switch": {"branches": [
                {"case": {"$eq": [{"$toUpper": {"$arrayElemAt": ["$$found.captures", 1]}}, unit]},
                 "then": 1024 ** power}
                for power, unit in enumerate("KMGT", 1)], "default": 1}},
        ]}}]},
    }}


def file_size_pipeline(media_type):
    pipeline = []
    if media_type == "tv":
        pipeline.extend([{"$unwind": "$seasons"}, {"$unwind": "$seasons.episodes"},
                         {"$project": {"telegram": "$seasons.episodes.telegram"}}])
    pipeline.extend([
        {"$unwind": "$telegram"},
        # Count each physical part once, never add the parent size as well.
        {"$unwind": {"path": "$telegram.parts", "preserveNullAndEmptyArrays": True}},
        {"$project": {"files": {"$ifNull": ["$telegram.parts", "$telegram"]}}},
        {"$project": {"bytes": {"$cond": [
            {"$and": [{"$isNumber": "$files.size_bytes"}, {"$gt": ["$files.size_bytes", 0]}]},
            "$files.size_bytes", _text_size_bytes()]}}},
        {"$group": {"_id": None, "files": {"$sum": 1}, "bytes": {"$sum": "$bytes"},
                    "unknown": {"$sum": {"$cond": [{"$gt": ["$bytes", 0]}, 0, 1]}}}},
    ])
    return pipeline


async def _calculate_library_totals(db):
    movies = series = episodes = streams = size = 0
    size_available = True
    media_bytes = media_files = unknown_files = 0
    for i in range(1, db.current_db_index + 1):
        storage = db.dbs.get(f"storage_{i}")
        if storage is None:
            continue
        movies += await storage["movie"].count_documents({})
        series += await storage["tv"].count_documents({})
        movie_rows = (
            await storage["movie"]
            .aggregate(
                [
                    {"$group": {"_id": None, "streams": {"$sum": {"$size": {"$ifNull": ["$telegram", []]}}}}},
                ]
            )
            .to_list(length=1)
        )
        episode_rows = (
            await storage["tv"]
            .aggregate(
                [
                    {"$unwind": "$seasons"},
                    {"$unwind": "$seasons.episodes"},
                    {
                        "$group": {
                            "_id": None,
                            "episodes": {"$sum": 1},
                            "streams": {"$sum": {"$size": {"$ifNull": ["$seasons.episodes.telegram", []]}}},
                        }
                    },
                ]
            )
            .to_list(length=1)
        )
        streams += movie_rows[0]["streams"] if movie_rows else 0
        if episode_rows:
            episodes += episode_rows[0]["episodes"]
            streams += episode_rows[0]["streams"]
        for media_type in ("movie", "tv"):
            rows = await storage[media_type].aggregate(file_size_pipeline(media_type)).to_list(length=1)
            if rows:
                media_bytes += rows[0]["bytes"]
                media_files += rows[0]["files"]
                unknown_files += rows[0]["unknown"]
        try:
            size += (await storage.command("dbStats"))["dataSize"]
        except Exception:
            size_available = False
    return {
        "movies": movies,
        "series": series,
        "episodes": episodes,
        "streams": streams,
        "files": media_files,
        "media_size_bytes": media_bytes,
        "unknown_size_files": unknown_files,
        "titles": movies + series,
        "size_bytes": size if size_available else None,
        "size": f"{size / 1000**2:.2f} MB" if size_available else "Unavailable",
    }


async def library_totals(db, fresh=False):
    """Full-collection aggregations are heavy on big libraries, so they are cached."""
    global _CACHE, _CACHE_AT
    if fresh or _CACHE is None or time.monotonic() - _CACHE_AT > CACHE_SECONDS:
        _CACHE, _CACHE_AT = await _calculate_library_totals(db), time.monotonic()
    return _CACHE


def live_counts(entries, now, stale_seconds=180):
    active = []
    for entry in entries:
        idle = now - (entry.get("last_ts") or entry.get("start_ts") or 0)
        if (entry.get("status") or "active") != "active" or idle > stale_seconds:
            continue
        if not entry.get("total_bytes") and idle > 60:
            continue
        active.append(entry)
    users = {e.get("meta", {}).get("token") for e in active}
    users.discard(None)
    users.discard("")
    return {"live_streams": len(active), "active_users": len(users)}


def resource_usage_status():
    """Best-effort host/container swap usage snapshot."""
    from pathlib import Path

    swap_total = swap_free = 0
    try:
        for line in Path('/proc/meminfo').read_text().splitlines():
            if line.startswith('SwapTotal:'):
                swap_total = int(line.split()[1]) * 1024
            elif line.startswith('SwapFree:'):
                swap_free = int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        swap_total = swap_free = None

    if swap_total is None:
        swap = {'total_bytes': None, 'used_bytes': None, 'free_bytes': None, 'display': 'Unavailable'}
    else:
        swap_used = max(0, swap_total - (swap_free or 0))
        swap = {
            'total_bytes': swap_total, 'used_bytes': swap_used, 'free_bytes': swap_free,
            'display': f'{(swap_free or 0) / 1024**3:.2f}/{swap_total / 1024**3:.2f} GB Free',
        }
    return {'swap': swap}


def format_stats(s):
    ram = s.get("ram") or {}
    free, total = ram.get("free_bytes"), ram.get("total_bytes")
    memory = (
        f"{free / 1024**3:.2f}/{total / 1024**3:.2f} GB Free"
        if free is not None and total is not None
        else "Unavailable"
    )
    return (
        "📊 System Stats\n\n"
        f"🧠 RAM: {memory}\n"
        f"♻️ Swap: {(s.get('swap') or {}).get('display', 'Unavailable')}\n"
        f'🏷️ Version: {s["version"]}\n'
        f'⏱️ Uptime: {s["uptime"]}\n\n'
        "📚 Media Library\n"
        f'🎬 Movies: {s["movies"]:,}\n'
        f'📺 TV shows: {s["tv_shows"]:,}\n'
        f'🎞️ Episodes: {s["episodes"]:,}\n'
        f'📂 Files: {s["files"]:,}\n'
        f'📚 Total titles: {s["titles"]:,}\n'
        f'📡 DB channels: {s.get("auth_channels", 0) + s.get("manual_channels", 0):,}\n'
        f'💾 Telegram File Size: {s["media_size"]}\n'
        + (f'❔ Unknown File: {s["unknown_size_files"]:,}\n' if s.get("unknown_size_files", 0) else "") +
        f'🗄️ DB size: {s["db_size"]}\n\n'
        "🟢 Live Activity\n"
        f'▶️ Live streams: {s["live_streams"]:,}\n'
        f'👥 Active users: {s["active_users"]:,}\n'
    )


async def collect_stats(db, refresh=False):
    from Backend import StartTime, __version__
    from Backend.helper.custom_dl import ACTIVE_STREAMS, STALE_STREAM_IDLE
    from Backend.helper.pyro import get_readable_file_size, get_readable_time
    from Backend.helper.settings_manager import SettingsManager
    from Backend.helper.system_memory import memory_status

    totals = await library_totals(db, fresh=refresh)
    size = totals["size_bytes"]
    try:
        db_stats = await db.get_database_stats()
        index_size_bytes = sum(int(item.get("storageSize") or 0) for item in db_stats)
        storage_nodes = len(db_stats)
    except Exception:
        index_size_bytes = None
        storage_nodes = 0
    from Backend.pyrofork.bot import multi_clients
    live = live_counts(list(ACTIVE_STREAMS.values()), time.time(), STALE_STREAM_IDLE)
    # Viewer presence is tracked independently from active stream sessions. A
    # user browsing Stremio is online even when they are not currently playing.
    try:
        from Backend.helper.analytics import get_activity_overview
        activity = await get_activity_overview(page=1, per_page=1)
        active_users = int(activity.get("online_count") or 0)
    except Exception:
        active_users = 0
    return {
        **totals,
        **resource_usage_status(),
        **live,
        "active_users": active_users,
        "index_size": f"{index_size_bytes / 1000**2:.1f} MB" if index_size_bytes is not None else "Unavailable",
        "storage_nodes": storage_nodes,
        "connected_bots": len(multi_clients),
        "version": __version__,
        "ram": memory_status(),
        "uptime": get_readable_time(int(time.time() - StartTime)),
        "tv_shows": totals["series"],
        "media_size": format_media_size(totals["media_size_bytes"]),
        "db_size": get_readable_file_size(size) if size is not None else "Unavailable",
        "auth_channels": len(SettingsManager.current().auth_channels),
        "manual_channels": len(SettingsManager.current().manual_channels),
    }


def format_media_size(total_bytes):
    #----- 1024-based like the per-file sizes, on the dashboard, library, settings and /stats
    from Backend.helper.pyro import get_readable_file_size
    return get_readable_file_size(int(total_bytes))
