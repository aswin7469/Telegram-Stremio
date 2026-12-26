"""
TMDB helpers for the public /library page.

* Related titles    -> GET /movie/{id}/recommendations  (or /tv/{id}/recommendations)
* Franchise parts   -> GET /movie/{id}  (belongs_to_collection.id)
                       GET /collection/{collection_id}  (parts[])

TMDB is used ONLY for these two things; browsing, filters and search come from
Caitlin's own catalogues. Collection parts and recommendations are returned
whether or not they are in the library; ``in_library`` marks the ones that are.

TMDB does not guarantee that ``parts`` is chronological, so parts are sorted by
``release_date`` ascending (undated entries last) and the first one is flagged
as the "Start Here" entry.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional

import httpx

from Backend import db
from Backend.helper.metadata import tmdb_api_key
from Backend.logger import LOGGER

_API = "https://api.themoviedb.org/3"
_IMG = "https://image.tmdb.org/t/p/w342"

_TRENDING_TTL = 600
_RELATED_TTL = 1800
_related_cache: Dict[tuple, tuple[float, dict]] = {}
_locks: Dict[tuple, asyncio.Lock] = {}


def _tmdb_type(media_type: str) -> str:
    return "tv" if media_type in ("tv", "series") else "movie"


async def _get_json(client: httpx.AsyncClient, path: str, **params) -> Optional[dict]:
    key = tmdb_api_key()
    if not key:
        return None
    try:
        resp = await client.get(f"{_API}{path}", params={"api_key": key, **params})
        if resp.status_code == 200:
            return resp.json()
        LOGGER.warning("[Library TMDB] %s returned %s", path, resp.status_code)
    except Exception as exc:  # network / JSON errors must never break the page
        LOGGER.warning("[Library TMDB] %s failed: %s", path, exc)
    return None


# --------------------------------------------------------------------------
# Local-library lookup (so related titles can open inside the drawer)
# --------------------------------------------------------------------------
async def _local_keys(tmdb_ids: List[int], media_type: str) -> Dict[int, str]:
    """Map tmdb_id -> library key for titles that have files in this library."""
    if not tmdb_ids:
        return {}
    col = "tv" if media_type in ("tv", "series") else "movie"
    has_files = {
        "$and": [
            {"seasons.episodes.telegram.0": {"$exists": True}} if col == "tv"
            else {"telegram.0": {"$exists": True}},
            {"$or": [{"visibility": {"$exists": False}}, {"visibility": "public"}]},
        ]
    }
    found: Dict[int, str] = {}
    storage_keys = [k for k in db.dbs if str(k).startswith("storage_")]
    for db_key in storage_keys:
        try:
            idx = int(str(db_key).split("_", 1)[1])
        except ValueError:
            continue
        try:
            cursor = db.dbs[db_key][col].find(
                {"$and": [{"tmdb_id": {"$in": tmdb_ids}}, has_files]}, {"tmdb_id": 1, "imdb_id": 1}
            )
            async for doc in cursor:
                try:
                    tid = int(doc.get("tmdb_id"))
                except (TypeError, ValueError):
                    continue
                found.setdefault(tid, {"key": f"{col}-{idx}-{tid}", "imdb_id": doc.get("imdb_id") or ""})
        except Exception as exc:
            LOGGER.warning("[Library TMDB] local lookup failed in %s: %s", db_key, exc)
    return found


def _card(item: dict, media_type: str, local: Dict[int, str]) -> dict:
    tid = item.get("id")
    date = item.get("release_date") or item.get("first_air_date") or ""
    poster = item.get("poster_path")
    return {
        "tmdb_id": tid,
        "media_type": _tmdb_type(media_type),
        "title": item.get("title") or item.get("name") or "Untitled",
        "year": date[:4] if date else "",
        "release_date": date,
        "poster": f"{_IMG}{poster}" if poster else "",
        "rating": round(float(item.get("vote_average") or 0), 1),
        "overview": item.get("overview") or "",
        "key": (local.get(tid) or {}).get("key"),
        "imdb_id": (local.get(tid) or {}).get("imdb_id") or "",
        "in_library": tid in local,
        "tmdb_url": f"https://www.themoviedb.org/{_tmdb_type(media_type)}/{tid}",
    }


# --------------------------------------------------------------------------
# Similar + collection
# --------------------------------------------------------------------------
async def get_related(media_type: str, tmdb_id: int, limit: int = 18) -> dict:
    """TMDB recommendations and (for movies) the franchise collection the title belongs to."""
    out: dict = {"similar": [], "collection": None, "available": bool(tmdb_api_key())}
    if not out["available"] or not tmdb_id:
        return out

    tmdb_type = _tmdb_type(media_type)
    cache_key = (tmdb_type, int(tmdb_id))
    cached = _related_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < _RELATED_TTL:
        return cached[1]

    async with httpx.AsyncClient(timeout=12.0) as client:
        similar_task = _get_json(client, f"/{tmdb_type}/{tmdb_id}/recommendations", page=1)
        detail_task = (
            _get_json(client, f"/movie/{tmdb_id}") if tmdb_type == "movie" else asyncio.sleep(0, result=None)
        )
        similar_data, detail = await asyncio.gather(similar_task, detail_task)

        # --- franchise / collection (movies only: TMDB has no TV collections)
        collection_raw: Optional[dict] = None
        belongs = (detail or {}).get("belongs_to_collection") or {}
        collection_id = belongs.get("id")
        if collection_id:
            collection_raw = await _get_json(client, f"/collection/{collection_id}")

    similar_items = [i for i in ((similar_data or {}).get("results") or []) if i.get("id") != tmdb_id][:limit]
    parts_raw = list((collection_raw or {}).get("parts") or [])

    all_ids = [i["id"] for i in similar_items if i.get("id")] + [p["id"] for p in parts_raw if p.get("id")]
    local = await _local_keys(list({int(i) for i in all_ids}), media_type)

    out["similar"] = [_card(i, media_type, local) for i in similar_items]

    if collection_raw and parts_raw:
        # TMDB gives no ordering guarantee -> oldest first, undated last.
        parts_raw.sort(key=lambda p: (not p.get("release_date"), p.get("release_date") or "", p.get("id") or 0))
        parts = []
        for idx, part in enumerate(parts_raw, start=1):
            card = _card(part, "movie", local)
            card["part"] = idx
            card["start_here"] = idx == 1
            card["current"] = part.get("id") == tmdb_id
            parts.append(card)
        out["collection"] = {
            "id": collection_raw.get("id"),
            "name": collection_raw.get("name") or belongs.get("name") or "Collection",
            "overview": collection_raw.get("overview") or "",
            "parts": parts,
        }

    _related_cache[cache_key] = (time.monotonic(), out)
    if len(_related_cache) > 400:
        for k in sorted(_related_cache, key=lambda k: _related_cache[k][0])[:80]:
            _related_cache.pop(k, None)
    return out
