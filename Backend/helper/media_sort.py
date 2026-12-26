"""Dashboard sorting that is gentle on MongoDB.

Sizes are stored as text ("1.40GB"), so the server cannot order them. Each
collection is read once with a tiny projection, ordered here (across every
storage DB) and cached; a page then fetches only its own documents by _id.
"""
import asyncio
import re
import time

from Backend.helper.bounded import BoundedDict

SORT_OPTIONS = ("modified", "added", "size")

_TTL = 600          # browsing
_SEARCH_TTL = 60    # search results
_UNITS = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3, "TB": 1024**4, "PB": 1024**5}
_SIZE = re.compile(r"([\d.]+)\s*([KMGTP]?B)", re.I)

_cache = BoundedDict(64)
_lock = asyncio.Lock()


def clear_sort_cache() -> None:
    _cache.clear()


def _bytes(text) -> float:
    match = _SIZE.search(str(text or ""))
    try:
        return float(match.group(1)) * _UNITS[match.group(2).upper()] if match else 0.0
    except ValueError:
        return 0.0


def _value(doc: dict, media_type: str, sort_by: str) -> float:
    if sort_by == "added":
        return doc["_id"].generation_time.timestamp()
    if sort_by == "size":
        if media_type == "movie":
            files = doc.get("telegram") or []
        else:
            files = [f for s in doc.get("seasons") or [] for e in s.get("episodes") or []
                     for f in e.get("telegram") or []]
        return max((_bytes(f.get("size")) for f in files), default=0.0)
    updated = doc.get("updated_on")
    return updated.timestamp() if hasattr(updated, "timestamp") else 0.0


def _projection(media_type: str, sort_by: str) -> dict:
    if sort_by == "size":
        prefix = "telegram" if media_type == "movie" else "seasons.episodes.telegram"
        return {f"{prefix}.size": 1}
    return {"_id": 1} if sort_by == "added" else {"updated_on": 1}


async def _ordered(db, media_type: str, sort_by: str, query: dict, ttl: int) -> list:
    """[(value, _id, db_index)] for every match, largest/newest first."""
    key = (media_type, sort_by, repr(query))
    async with _lock:  # one build at a time, however many tabs ask
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
        rows = []
        for index in range(1, db.current_db_index + 1):
            cursor = db.dbs[f"storage_{index}"][media_type].find(query, _projection(media_type, sort_by))
            async for doc in cursor.batch_size(500):
                rows.append((_value(doc, media_type, sort_by), doc["_id"], index))
        rows.sort(key=lambda row: (row[0], row[1]), reverse=True)
        _cache[key] = (time.monotonic(), rows)
        return rows


async def sorted_page(db, media_type, sort_by, page, page_size, query=None,
                      projection=None, searching=False):
    """Return (documents for this page, total matches)."""
    rows = await _ordered(db, media_type, sort_by, query or {}, _SEARCH_TTL if searching else _TTL)
    wanted = rows[(page - 1) * page_size: page * page_size]
    ids_by_db = {}
    for _, doc_id, index in wanted:
        ids_by_db.setdefault(index, []).append(doc_id)

    async def fetch(index, ids):
        cursor = db.dbs[f"storage_{index}"][media_type].find({"_id": {"$in": ids}}, projection)
        return [((index, doc["_id"]), doc) async for doc in cursor]

    batches = await asyncio.gather(*(fetch(i, ids) for i, ids in ids_by_db.items()))
    found = dict(pair for batch in batches for pair in batch)
    docs = [{**found[(i, _id)], "db_index": i} for _, _id, i in wanted if (i, _id) in found]
    return docs, len(rows)
