"""
Helper utilities for the public /library explorer.

Speed model
-----------
* Cards are built from a slim projection (no ``telegram`` / ``seasons`` arrays),
  so a page of 36 titles never drags file lists or filename parsing along.
* Language chips read Caitlin's own auto-catalogues (``custom_catalogs`` items:
  the same data every Stremio / Nuvio client, including unauthenticated ones,
  is served). Only the visible page is hydrated from the storage databases.
* The "All" view mirrors the public Stremio catalogue query (public visibility,
  catalogue-exclusive titles hidden, same slim projection).
* Sorting is Popular or Latest Releases (the order of the Latest Releases movie/series catalogue).
  Search ignores chips and sorting and runs a title-only lookup.
* Ledger stats are served by their own endpoint so they never block the grid.
* TMDB is used only for recommendations / franchise collections
  (see ``library_tmdb``).
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from Backend import db
from Backend.helper.auto_catalog import AUTO_CATALOG_DEFINITIONS
from Backend.helper.metadata.common import COMBINED_EPISODE_BASE, COMBINED_SEASON
from Backend.helper.metadata import resolve_cover_url
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER

# ---------------------------------------------------------------------------
# Caches
# ---------------------------------------------------------------------------
_STATS_CACHE: Dict[str, Any] = {"data": None, "expires": 0}
_QUERY_CACHE: Dict[str, tuple[float, dict]] = {}
_ITEM_CACHE: Dict[str, tuple[float, dict]] = {}
_CATALOGUE_CACHE: Dict[str, tuple[float, dict]] = {}
_CHIP_CACHE: Dict[str, Any] = {"data": None, "expires": 0.0}
_CACHE_MAX_ENTRIES = 300
_CACHE_TTL = 120          # list pages
_CATALOGUE_TTL = 90       # catalogue member lists
_catalogue_locks: Dict[str, asyncio.Lock] = {}

# ---------------------------------------------------------------------------
# Filters == Caitlin's Language auto-catalogues (auto_<key>)
# ---------------------------------------------------------------------------
LANGUAGE_FILTERS: List[Dict[str, str]] = [
    {"key": d["key"], "name": d["name"]}
    for d in AUTO_CATALOG_DEFINITIONS
    if d.get("group") == "Language"
]
_LANG_FILTER_BY_KEY = {f["key"]: f for f in LANGUAGE_FILTERS}
_LEGACY_FILTER_ALIASES = {"hindi": "bollywood"}

# Slim card projection: never pull file lists / episode trees for the grid.
_CARD_FIELDS = {
    "_id": 0, "tmdb_id": 1, "imdb_id": 1, "title": 1, "title_english": 1,
    "original_title": 1, "release_year": 1, "poster": 1, "rating": 1,
    "genres": 1, "db_index": 1, "popularity": 1,
    "telegram.name": 1,   # names only: lets movie cards detect cam-only titles cheaply
}
_POSTER_OK = {"poster": {"$exists": True, "$nin": [None, ""], "$not": {"$regex": r"/api/image\?", "$options": "i"}}}
_PUBLIC = {"$or": [{"visibility": {"$exists": False}}, {"visibility": "public"}]}
_NOT_EXCLUSIVE = {"$or": [{"exclusive_catalog_id": {"$exists": False}}, {"exclusive_catalog_id": None}]}
_NOT_EXCLUSIVE_SEARCH = {"$or": [
    {"exclusive_catalog_id": {"$exists": False}}, {"exclusive_catalog_id": None}, {"exclusive_searchable": True},
]}
_SEARCH_CAP = 120   # max results kept per query (quick search, not a crawler)


def normalize_filter(filter_tag: str) -> str:
    tag = (filter_tag or "all").strip().lower()
    return _LEGACY_FILTER_ALIASES.get(tag, tag)


def _col(media_type: str) -> str:
    return "tv" if media_type in ("tv", "series") else "movie"


def _storage_indexes() -> List[int]:
    out: List[int] = []
    for k in db.dbs:
        if str(k).startswith("storage_"):
            try:
                out.append(int(str(k).split("_", 1)[1]))
            except ValueError:
                continue
    return sorted(out)


def clear_library_cache() -> None:
    """Invalidate every in-memory library cache."""
    global _STATS_CACHE
    _STATS_CACHE = {"data": None, "expires": 0}
    _QUERY_CACHE.clear()
    _ITEM_CACHE.clear()
    _CATALOGUE_CACHE.clear()
    _CHIP_CACHE.update(data=None, expires=0.0)
    _OTT_CACHE.clear()
    _LANDING_CACHE.clear()


def _get_from_cache(cache: dict, key: str) -> Optional[dict]:
    hit = cache.get(key)
    if hit and time.time() < hit[0]:
        return hit[1]
    cache.pop(key, None)
    return None


def _set_in_cache(cache: dict, key: str, val: dict, ttl: int = _CACHE_TTL) -> None:
    if len(cache) >= _CACHE_MAX_ENTRIES:
        for k in sorted(cache, key=lambda k: cache[k][0])[: _CACHE_MAX_ENTRIES // 5]:
            cache.pop(k, None)
    cache[key] = (time.time() + ttl, val)


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------
def card_from_doc(doc: dict, media_type: str, db_index: Optional[int] = None) -> dict:
    mt = _col(media_type)
    idx = db_index or doc.get("db_index") or 1
    tmdb_id = doc.get("tmdb_id")
    genres = doc.get("genres") or []
    cam_only = False
    if mt == "movie":
        cam_only = _cam_only(doc.get("telegram") or [], doc.get("title") or "")
    return {
        "in_library": True,
        "cam_only": cam_only,
        "key": f"{mt}-{idx}-{tmdb_id}",
        "type": mt,
        "tmdb_id": tmdb_id,
        "imdb_id": doc.get("imdb_id") or "",
        "title": doc.get("title_english") or doc.get("title") or "Unknown",
        "release_year": doc.get("release_year"),
        "poster": resolve_cover_url(doc.get("poster") or ""),
        "rating": doc.get("rating"),
        "genres": genres[:2],
    }


def _cam_only(files: list, title: str = "") -> bool:
    """True when every indexed file is a theatrical rip (CAM / HDCAM / TS / TC)."""
    from Backend.helper.low_quality import release_flags
    named = [f for f in files if isinstance(f, dict) and f.get("name")]
    return bool(named) and all(release_flags(f, title)[0] for f in named)


def _ts(value: Any) -> str:
    if value is None:
        return ""
    iso = getattr(value, "isoformat", None)
    return iso() if iso else str(value)


async def _hydrate(refs: List[Tuple[str, int, int]]) -> List[dict]:
    """refs: (media_type, db_index, tmdb_id) -> card dicts, order preserved."""
    if not refs:
        return []
    groups: Dict[Tuple[int, str], List[int]] = {}
    for mt, idx, tid in refs:
        groups.setdefault((idx, mt), []).append(tid)

    async def _fetch(idx: int, mt: str, ids: List[int]):
        storage = db.dbs.get(f"storage_{idx}")
        if storage is None:
            return idx, mt, []
        try:
            docs = await storage[mt].find({"tmdb_id": {"$in": ids}}, _CARD_FIELDS).to_list(None)
        except Exception as exc:
            LOGGER.warning("[Library] hydrate failed in storage_%s/%s: %s", idx, mt, exc)
            docs = []
        return idx, mt, docs

    found = await asyncio.gather(*(_fetch(i, m, ids) for (i, m), ids in groups.items()))
    lookup: Dict[Tuple[str, int, int], dict] = {}
    for idx, mt, docs in found:
        for d in docs:
            try:
                lookup[(mt, idx, int(d.get("tmdb_id")))] = d
            except (TypeError, ValueError):
                continue
    return [card_from_doc(lookup[r], r[0], r[1]) for r in refs if r in lookup]


# ---------------------------------------------------------------------------
# Catalogue-backed chips
# ---------------------------------------------------------------------------
async def get_filter_chips() -> List[Dict[str, Any]]:
    """Language chips for catalogues that are visible and actually contain titles."""
    now = time.time()
    if _CHIP_CACHE["data"] is not None and now < _CHIP_CACHE["expires"]:
        return _CHIP_CACHE["data"]
    chips: List[Dict[str, Any]] = []
    try:
        rows = await db.dbs["tracking"]["custom_catalogs"].find(
            {"auto_key": {"$in": [f"auto_{f['key']}" for f in LANGUAGE_FILTERS]}},
            {"auto_key": 1, "visible": 1, "visibility": 1, "item_count": 1},
        ).to_list(None)
        live = {
            r["auto_key"].removeprefix("auto_")
            for r in rows
            if r.get("visible", True) and r.get("visibility", "public") == "public" and (r.get("item_count") or 0) > 0
        }
        chips = [f for f in LANGUAGE_FILTERS if f["key"] in live]
    except Exception as exc:
        LOGGER.warning("[Library] chip lookup failed: %s", exc)
        chips = list(LANGUAGE_FILTERS)
    _CHIP_CACHE.update(data=chips, expires=now + 120)
    return chips


async def _load_catalogue(key: str) -> dict:
    """Public member list of one auto-catalogue, as slim sortable refs."""
    cached = _CATALOGUE_CACHE.get(key)
    if cached and time.time() < cached[0]:
        return cached[1]
    lock = _catalogue_locks.setdefault(key, asyncio.Lock())
    async with lock:
        cached = _CATALOGUE_CACHE.get(key)
        if cached and time.time() < cached[0]:
            return cached[1]
        doc = await db.dbs["tracking"]["custom_catalogs"].find_one(
            {"auto_key": f"auto_{key}"},
            {
                "visible": 1, "visibility": 1,
                "items.tmdb_id": 1, "items.db_index": 1, "items.media_type": 1,
                "items.visibility": 1, "items.popularity": 1, "items.vote_average": 1,
                "items.recent_activity_on": 1, "items.first_added_on": 1,
                "items.release_date": 1,
            },
        ) or {}
        cat_vis = doc.get("visibility") or ("public" if doc.get("visible", True) else "owner")
        refs: List[dict] = []
        seen = set()
        for it in doc.get("items") or []:
            vis = it.get("visibility") if it.get("visibility") in ("public", "tokens", "owner") else cat_vis
            if vis != "public":
                continue
            try:
                tid = int(it.get("tmdb_id"))
                idx = int(it.get("db_index") or 1)
            except (TypeError, ValueError):
                continue
            mt = _col(it.get("media_type") or "movie")
            if (mt, tid) in seen:
                continue
            seen.add((mt, tid))
            refs.append({
                "mt": mt, "idx": idx, "id": tid,
                "pop": float(it.get("popularity") or 0),
                "vote": float(it.get("vote_average") or 0),
                "recent": _ts(it.get("recent_activity_on") or it.get("first_added_on")),
                "date": _ts(it.get("release_date")),
            })
        entry = {"refs": refs, "views": {}, "poster_ok": None}
        _CATALOGUE_CACHE[key] = (time.time() + _CATALOGUE_TTL, entry)
        return entry


async def _poster_ok(entry: dict) -> set:
    """(mt, tmdb_id) that have a real poster. Only used when 'hide missing posters' is on."""
    if entry["poster_ok"] is not None:
        return entry["poster_ok"]
    groups: Dict[Tuple[int, str], List[int]] = {}
    for r in entry["refs"]:
        groups.setdefault((r["idx"], r["mt"]), []).append(r["id"])

    async def _fetch(idx: int, mt: str, ids: List[int]):
        storage = db.dbs.get(f"storage_{idx}")
        if storage is None:
            return mt, []
        try:
            return mt, await storage[mt].find(
                {"tmdb_id": {"$in": ids}, **_POSTER_OK}, {"_id": 0, "tmdb_id": 1}
            ).to_list(None)
        except Exception:
            return mt, []

    ok = set()
    for mt, docs in await asyncio.gather(*(_fetch(i, m, ids) for (i, m), ids in groups.items())):
        for d in docs:
            try:
                ok.add((mt, int(d["tmdb_id"])))
            except (KeyError, TypeError, ValueError):
                continue
    entry["poster_ok"] = ok
    return ok


async def _catalogue_page(key: str, media_type: str, sort_by: str, page: int, page_size: int) -> dict:
    entry = await _load_catalogue(key)
    want = None if media_type == "all" else _col(media_type)
    hide = SettingsManager.current().hide_missing_posters
    view_key = (want, sort_by, hide)
    ordered = entry["views"].get(view_key)
    if ordered is None:
        refs = [r for r in entry["refs"] if want is None or r["mt"] == want]
        if hide:
            ok = await _poster_ok(entry)
            refs = [r for r in refs if (r["mt"], r["id"]) in ok]
        if sort_by == "latest":
            # Same order Nuvio/Stremio get from the Latest Releases catalogue; titles
            # outside it follow, newest activity first.
            latest = await _load_catalogue("latest_releases")
            rank = {(r["mt"], r["id"]): r["recent"] for r in latest["refs"]}
            refs.sort(key=lambda r: ((r["mt"], r["id"]) in rank,
                                     rank.get((r["mt"], r["id"]), r["recent"])), reverse=True)
        elif sort_by == "recent":
            refs.sort(key=lambda r: r["recent"], reverse=True)
        else:  # trending / popular
            refs.sort(key=lambda r: (r["pop"], r["vote"]), reverse=True)
        ordered = refs
        entry["views"][view_key] = ordered

    total = len(ordered)
    chunk = ordered[(page - 1) * page_size: page * page_size]
    items = await _hydrate([(r["mt"], r["idx"], r["id"]) for r in chunk])
    return {
        "total": total, "page": page, "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size), "items": items,
    }


# ---------------------------------------------------------------------------
# "All" view: same query the public Stremio catalogue runs
# ---------------------------------------------------------------------------
async def _browse_all(media_type: str, sort_by: str, page: int, page_size: int) -> dict:
    if sort_by == "latest":
        # Latest Releases = the Latest Releases catalogue (movies + series). Fall back to
        # newest activity only while that catalogue has not been built yet.
        entry = await _load_catalogue("latest_releases")
        if entry["refs"]:
            return await _catalogue_page("latest_releases", media_type, "latest", page, page_size)
        sort_by = "recent"
    parts = [_PUBLIC, _NOT_EXCLUSIVE]
    if SettingsManager.current().hide_missing_posters:
        parts.append(_POSTER_OK)
    flt = {"$and": parts}

    if sort_by == "recent":
        sort_params = [("recent_activity_on", "desc")]
    else:
        sort_params = [("popularity", "desc")]

    if media_type in ("movie",):
        res = await db.sort_movies(sort_params, page, page_size, extra_filter=flt, projection=_CARD_FIELDS)
        total = res.get("total_count", 0)
        items = [card_from_doc(d, "movie") for d in res.get("movies", [])]
        pages = (total + page_size - 1) // page_size
    elif media_type in ("tv", "series"):
        res = await db.sort_tv_shows(sort_params, page, page_size, extra_filter=flt, projection=_CARD_FIELDS)
        total = res.get("total_count", 0)
        items = [card_from_doc(d, "tv") for d in res.get("tv_shows", [])]
        pages = (total + page_size - 1) // page_size
    else:
        half = max(1, page_size // 2)
        m_res, t_res = await asyncio.gather(
            db.sort_movies(sort_params, page, half, extra_filter=flt, projection=_CARD_FIELDS),
            db.sort_tv_shows(sort_params, page, half, extra_filter=flt, projection=_CARD_FIELDS),
        )
        m_total, t_total = m_res.get("total_count", 0), t_res.get("total_count", 0)
        total = m_total + t_total
        items = [card_from_doc(d, "movie") for d in m_res.get("movies", [])]
        items += [card_from_doc(d, "tv") for d in t_res.get("tv_shows", [])]
        pages = max((m_total + half - 1) // half, (t_total + half - 1) // half)
    return {
        "total": total, "page": page, "page_size": page_size,
        "pages": max(1, pages), "items": items,
    }


# ---------------------------------------------------------------------------
# Quick search (no chips, no sorting)
# ---------------------------------------------------------------------------
def _compact_alnum(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(text or "").casefold())


def _search_match(q: str) -> dict:
    if re.fullmatch(r"tt\d{5,}", q, re.I):
        return {"imdb_id": q.lower()}
    if q.isdigit():
        n = int(q)
        if len(q) == 4 and 1880 <= n <= 2100:
            return {"release_year": {"$in": [n, q]}}
        return {"tmdb_id": n}
    rx = {"$regex": ".*".join(re.escape(w) for w in q.split()), "$options": "i"}
    return {"$or": [{"title": rx}, {"title_english": rx}, {"original_title": rx}]}


def _spaceless_match(compact: str) -> Optional[dict]:
    if len(compact) < 3 or len(compact) > 28:
        return None
    pattern = r"[\W_]*".join(re.escape(ch) for ch in compact)
    rx = {"$regex": pattern, "$options": "i"}
    return {"$or": [{"title": rx}, {"title_english": rx}, {"original_title": rx}]}


def _fuzzy_candidate_match(compact: str) -> Optional[dict]:
    if len(compact) < 4:
        return None
    anchors = []
    if len(compact) >= 3:
        anchors.append(re.escape(compact[:3]))
        if compact[-3:] != compact[:3]:
            anchors.append(re.escape(compact[-3:]))
    if not anchors:
        return None
    rx = {"$regex": "|".join(anchors), "$options": "i"}
    return {"$or": [{"title": rx}, {"title_english": rx}, {"original_title": rx}]}


def _fuzzy_ratio(doc: dict, compact_q: str) -> float:
    from difflib import SequenceMatcher
    if not compact_q:
        return 0.0
    best = 0.0
    for field in ("title_english", "title", "original_title"):
        c = _compact_alnum(doc.get(field))
        if not c:
            continue
        if compact_q in c:
            return 0.96
        r = SequenceMatcher(None, compact_q, c[: len(compact_q) + 6]).ratio()
        if r > best:
            best = r
        r_full = SequenceMatcher(None, compact_q, c).ratio()
        if r_full > best:
            best = r_full
    return best


def _search_rank(doc: dict, q: str) -> tuple:
    needle = q.casefold().strip()
    compact_q = _compact_alnum(needle)
    best = 4
    sim = 0.0
    for field in ("title_english", "title", "original_title"):
        t = str(doc.get(field) or "").casefold()
        if not t:
            continue
        c = _compact_alnum(t)
        if t == needle or (compact_q and c == compact_q):
            best = min(best, 0)
        elif t.startswith(needle) or (compact_q and c.startswith(compact_q)):
            best = min(best, 1)
        elif re.search(r"\b" + re.escape(needle), t):
            best = min(best, 2)
        elif needle in t or (compact_q and compact_q in c):
            best = min(best, 3)
    if best == 4 and compact_q:
        sim = _fuzzy_ratio(doc, compact_q)
    return (best, -sim, -float(doc.get("popularity") or 0))


async def _quick_search(q: str, media_type: str, page: int, page_size: int) -> dict:
    base_parts = [_PUBLIC, _NOT_EXCLUSIVE_SEARCH]
    if SettingsManager.current().hide_missing_posters:
        base_parts.append(_POSTER_OK)
    cols = ["movie", "tv"] if media_type == "all" else [_col(media_type)]

    async def _run_query(match_clause: dict, limit_n: int):
        flt = {"$and": [match_clause, *base_parts]}
        async def _one(idx: int, col: str):
            try:
                docs = await db.dbs[f"storage_{idx}"][col].find(flt, _CARD_FIELDS).limit(limit_n).to_list(None)
            except Exception as exc:
                LOGGER.warning("[Library] search failed in storage_%s/%s: %s", idx, col, exc)
                return []
            for d in docs:
                d["_col"] = col
                d["db_index"] = d.get("db_index") or idx
            return docs
        return await asyncio.gather(*(_one(i, c) for i in _storage_indexes() for c in cols))

    merged: Dict[Tuple[str, Any], dict] = {}
    for docs in await _run_query(_search_match(q), 40):
        for d in docs:
            merged.setdefault((d["_col"], d.get("tmdb_id")), d)

    # Dynamic suggestions: only run lightweight spaceless / minor-typo pass when primary hits are sparse.
    is_id_or_year = bool(re.fullmatch(r"tt\d{5,}", q, re.I) or q.isdigit())
    compact_q = _compact_alnum(q)
    if not is_id_or_year and len(compact_q) >= 3 and len(merged) < 10:
        sp = _spaceless_match(compact_q)
        if sp:
            for docs in await _run_query(sp, 25):
                for d in docs:
                    merged.setdefault((d["_col"], d.get("tmdb_id")), d)
    if not is_id_or_year and len(compact_q) >= 4 and len(merged) < 8:
        fz = _fuzzy_candidate_match(compact_q)
        if fz:
            for docs in await _run_query(fz, 45):
                for d in docs:
                    k = (d["_col"], d.get("tmdb_id"))
                    if k not in merged and _fuzzy_ratio(d, compact_q) >= 0.62:
                        merged[k] = d

    ranked = sorted(merged.values(), key=lambda d: _search_rank(d, q))[:_SEARCH_CAP]
    total = len(ranked)
    chunk = ranked[(page - 1) * page_size: page * page_size]
    return {
        "total": total, "page": page, "page_size": page_size,
        "pages": max(1, (total + page_size - 1) // page_size),
        "items": [card_from_doc(d, d["_col"], d.get("db_index")) for d in chunk],
    }


# ---------------------------------------------------------------------------
# OTT filters: the same two lists the Nuvio catalogues serve (see ott_radar)
# ---------------------------------------------------------------------------
OTT_FILTERS = {"ott_upcoming": True, "ott_latest": False}   # legacy chip keys -> upcoming?
OTT_SORTS = {"ott_upcoming": True, "ott_latest": False}     # sort-menu values -> upcoming?
_OTT_CACHE: Dict[bool, tuple[float, List[dict]]] = {}
_OTT_TTL = 900
_ott_locks: Dict[bool, asyncio.Lock] = {}


def _ott_card(release: dict, upcoming: bool) -> Optional[dict]:
    doc = release.get("doc") or {}
    tid = doc.get("tmdb_id")
    if not tid:
        return None
    mt = _col(release.get("media_type") or doc.get("media_type") or "movie")
    date = release.get("date") or ""
    indexed = bool(doc.get("db_index")) and not doc.get("_ott_unindexed")
    if indexed:
        if (doc.get("visibility") or "public") != "public" or doc.get("exclusive_catalog_id"):
            return None
        card = card_from_doc(doc, mt, doc.get("db_index"))
    else:
        poster = doc.get("poster") or ""
        card = {
            "in_library": False, "cam_only": False, "key": None, "type": mt,
            "tmdb_id": tid, "imdb_id": doc.get("imdb_id") or "",
            "title": doc.get("title") or "Unknown", "release_year": doc.get("release_year"),
            "poster": poster, "rating": doc.get("rating") or None,
            "genres": (doc.get("genres") or [])[:2], "overview": (doc.get("description") or "")[:220],
        }
        card["missing_ref"] = _missing_ref(card)
    card["ott_date"] = date
    # "Upcoming": movies, or series that have not premiered yet. Series that are already
    # airing are "Ongoing", never "Upcoming".
    card["upcoming"] = bool(upcoming and (mt == "movie" or release.get("premiere")))
    # A movie that already has a real (non-CAM) copy in the library is no longer "upcoming" for us.
    if card["upcoming"] and indexed and mt == "movie" and card.get("in_library") and not card.get("cam_only"):
        card["upcoming"] = False
    card["_pop"] = float(doc.get("popularity") or doc.get("rating") or 0)
    card["_lang"] = str(doc.get("original_language") or "").lower()
    return card


async def _ott_entries(upcoming: bool) -> List[dict]:
    cached = _OTT_CACHE.get(upcoming)
    if cached and time.time() < cached[0]:
        return cached[1]
    lock = _ott_locks.setdefault(upcoming, asyncio.Lock())
    async with lock:
        cached = _OTT_CACHE.get(upcoming)
        if cached and time.time() < cached[0]:
            return cached[1]
        from Backend.helper.ott_radar import get_week_releases
        try:
            releases = await asyncio.wait_for(get_week_releases(upcoming=upcoming), timeout=45)
        except Exception as exc:
            LOGGER.warning("[Library] OTT list failed (upcoming=%s): %s", upcoming, exc)
            stale = _OTT_CACHE.get(upcoming)
            return stale[1] if stale else []
        cards = [c for c in (_ott_card(r, upcoming) for r in releases) if c]
        _OTT_CACHE[upcoming] = (time.time() + _OTT_TTL, cards)
        return cards


# Language chips -> TMDB original_language codes, so Upcoming / Latest on OTT can be narrowed by
# the same language chips as the rest of the library. Titles in the library are also matched through
# the language catalogue itself (covers Anime and anything the code list misses).
_LANG_CODES: Dict[str, set] = {
    "bollywood": {"hi"}, "korean": {"ko"}, "kdrama": {"ko"},
    "south_indian": {"te", "ta", "ml", "kn"}, "malayalam": {"ml"},
}


async def _ott_page(upcoming: bool, media_type: str, flt: str, sort_by: str, page: int, page_size: int) -> dict:
    want = None if media_type == "all" else _col(media_type)
    hide = SettingsManager.current().hide_missing_posters
    rows = [c for c in await _ott_entries(upcoming)
            if (want is None or c["type"] == want) and (not hide or c.get("poster"))]
    if flt in _LANG_FILTER_BY_KEY:
        codes = _LANG_CODES.get(flt, set())
        members = {(r["mt"], r["id"]) for r in (await _load_catalogue(flt))["refs"]}

        def _match(c: dict) -> bool:
            try:
                if (c["type"], int(c.get("tmdb_id"))) in members:
                    return True
            except (TypeError, ValueError):
                pass
            if flt == "kdrama" and c["type"] != "tv":
                return False
            return bool(c.get("_lang")) and c["_lang"] in codes

        rows = [c for c in rows if _match(c)]
    if sort_by == "trending":
        rows.sort(key=lambda c: c["_pop"], reverse=True)
    else:
        # Upcoming: soonest first. Latest on OTT: newest first.
        rows.sort(key=lambda c: c.get("ott_date") or "", reverse=not upcoming)
    total = len(rows)
    chunk = [{k: v for k, v in c.items() if k not in ("_pop", "_lang")}
             for c in rows[(page - 1) * page_size: page * page_size]]
    return {"total": total, "page": page, "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size), "items": chunk}


# ---------------------------------------------------------------------------
# Titles that match the search but are NOT in the library (shown with a red tag)
# ---------------------------------------------------------------------------
def _norm(text: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _missing_ref(c: dict) -> str:
    return f"{c['type']}:{c.get('tmdb_id') or ''}:{c.get('imdb_id') or ''}"


async def _missing_cards(q: str, media_type: str, library_items: List[dict]) -> List[dict]:
    """Request-search hits (Cinemeta first, TMDB fallback) that the library lacks."""
    from Backend.helper.requests_manager import media_exists, search_titles

    want = None if media_type == "all" else _col(media_type)
    have_ids = {(i["type"], int(i["tmdb_id"])) for i in library_items if i.get("tmdb_id")}
    have_names = {(i["type"], _norm(i["title"]), str(i.get("release_year") or "")[:4]) for i in library_items}
    try:
        hits = await asyncio.wait_for(search_titles(q), timeout=6)
    except Exception as exc:
        LOGGER.debug("[Library] missing-title search skipped for %r: %s", q, exc)
        return []

    hide = SettingsManager.current().hide_missing_posters
    cand: List[dict] = []
    for h in hits:
        mt = _col(h.get("media_type") or "movie")
        if want and mt != want:
            continue
        if hide and not h.get("poster"):
            continue
        tid = h.get("tmdb_id")
        if tid and (mt, int(tid)) in have_ids:
            continue
        if (mt, _norm(h.get("title")), str(h.get("year") or "")[:4]) in have_names:
            continue
        cand.append({**h, "media_type": mt})
    if not cand:
        return []

    async def _exists(h: dict) -> bool:
        try:
            return await media_exists(h["media_type"], h.get("tmdb_id"), h.get("imdb_id"),
                                      h.get("title"), h.get("year"))
        except Exception:
            return False

    flags = await asyncio.gather(*(_exists(h) for h in cand))
    out: List[dict] = []
    for h, exists in zip(cand, flags):
        if exists:
            continue
        card = {
            "in_library": False, "cam_only": False, "key": None,
            "type": h["media_type"], "tmdb_id": h.get("tmdb_id"), "imdb_id": h.get("imdb_id"),
            "title": h.get("title") or "Unknown", "release_year": h.get("year"),
            "poster": h.get("poster") or "", "rating": None, "genres": [],
            "overview": h.get("overview") or "",
        }
        card["missing_ref"] = _missing_ref(card)
        out.append(card)
    return out[:12]


_MISSING_CACHE: Dict[str, tuple[float, List[dict]]] = {}


async def search_missing(q: str, media_type: str = "all") -> List[dict]:
    """Not-in-library matches for a search, served separately so library hits show instantly."""
    q = (q or "").strip()
    if len(q) < 2:
        return []
    hide = int(SettingsManager.current().hide_missing_posters)
    key = f"{media_type}:{q.casefold()}:{hide}"
    hit = _get_from_cache(_MISSING_CACHE, key)
    if hit is not None:
        return hit
    cards = await _missing_cards(q, media_type, [])
    _set_in_cache(_MISSING_CACHE, key, cards, ttl=300)
    return cards


_LANDING_CACHE: Dict[str, tuple[float, dict]] = {}
_LANDING_TTL = 3600


async def get_title_landing(media_type: str, tmdb_id: Any) -> Optional[dict]:
    """Minimal title info for a shareable /title/<type>/<tmdb_id> link.

    Returns the library key when the title is public in Caitlin, otherwise the
    TMDB basics (the "Not in Caitlin" view). Cached for an hour, so repeated
    opens of a shared link cost at most one TMDB call per title per hour.
    Returns None when the title is unknown.
    """
    from Backend.helper.ott_radar import tmdb as tmdb_get

    col = _col(media_type)
    try:
        tid = int(tmdb_id)
    except (TypeError, ValueError):
        return None
    if tid <= 0:
        return None
    ck = f"{col}:{tid}"
    cached = _get_from_cache(_LANDING_CACHE, ck)
    if cached:
        return cached

    result: Optional[dict] = None
    for idx in _storage_indexes():
        storage = db.dbs.get(f"storage_{idx}")
        if storage is None:
            continue
        doc = await storage[col].find_one({"tmdb_id": tid})
        if doc and (doc.get("visibility") or "public") == "public":
            result = {
                "in_library": True,
                "key": f"{col}-{idx}-{tid}",
                "media_type": col,
                "tmdb_id": tid,
                "imdb_id": doc.get("imdb_id") or "",
                "title": doc.get("title_english") or doc.get("title") or "Unknown",
                "year": doc.get("release_year"),
                "poster": resolve_cover_url(doc.get("poster") or ""),
                "overview": doc.get("description") or doc.get("overview") or "",
                "rating": doc.get("rating"),
            }
            break

    if result is None:
        detail = await tmdb_get(f"/{col}/{tid}")
        if not detail or not (detail.get("title") or detail.get("name")):
            return None
        date = detail.get("release_date") or detail.get("first_air_date") or ""
        poster = detail.get("poster_path") or ""
        result = {
            "in_library": False,
            "key": None,
            "media_type": col,
            "tmdb_id": tid,
            "imdb_id": "",
            "title": detail.get("title") or detail.get("name"),
            "year": date[:4] if date else "",
            "poster": f"https://image.tmdb.org/t/p/w500{poster}" if poster else "",
            "overview": detail.get("overview") or "",
            "rating": detail.get("vote_average") or None,
        }
    _set_in_cache(_LANDING_CACHE, ck, result, _LANDING_TTL)
    return result


async def get_missing_details(media_type: str, tmdb_id: Any = None, imdb_id: str = "") -> dict:
    """Detail payload for a title that is not in the library (Open in Nuvio + Request)."""
    from Backend.helper.library_status import get_status
    from Backend.helper.ott_radar import tmdb as tmdb_get

    col = _col(media_type)
    tid = None
    try:
        tid = int(tmdb_id) if tmdb_id else None
    except (TypeError, ValueError):
        tid = None
    imdb = (imdb_id or "").strip().lower()
    if not tid and re.fullmatch(r"tt\d{5,}", imdb):
        found = await tmdb_get(f"/find/{imdb}", external_source="imdb_id")
        rows = found.get("tv_results" if col == "tv" else "movie_results") or []
        if rows:
            tid = rows[0].get("id")
    status = await get_status(col, tid) if tid else {}
    imdb = imdb or status.get("imdb_id") or ""
    stremio_id = imdb or (f"tmdb:{tid}" if tid else "")
    return {
        "in_library": False,
        "type": col,
        "tmdb_id": tid,
        "imdb_id": imdb,
        "overview": status.get("overview") or "",
        "status": {k: v for k, v in status.items() if k in ("ongoing", "next_episode", "ott_release", "ott_release_date", "ott_release_region", "cinema_release", "in_theaters", "ott_released", "coming_soon")},
        "nuvio_url": f"/open/nuvio/{col}/{stremio_id}" if stremio_id else None,
        "backdrop": (f"https://image.tmdb.org/t/p/w780{status['backdrop_path']}"
                     if status.get("backdrop_path") else ""),
    }


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------
async def get_library_stats() -> dict:
    """Library header totals. Same source and formatting as the dashboard and the bot's
    /stats (stats_display.library_totals + format_media_size); deliberately not cached
    here so the page never lags behind them."""
    from Backend.helper.stats_display import library_totals, format_media_size

    totals = await library_totals(db)
    media_bytes = int(totals.get("media_size_bytes") or 0)
    unknown = int(totals.get("unknown_size_files") or 0)
    return {
        "movies": int(totals.get("movies") or 0),
        "shows": int(totals.get("series") or 0),
        "total_files": int(totals.get("files") or 0),
        "file_size_bytes": media_bytes,
        "media_size": format_media_size(media_bytes, unknown),
        "updated_at": int(time.time()),
    }


async def query_library_list(
    media_type: str = "all",
    filter_tag: str = "all",
    sort_by: str = "trending",
    query: str = "",
    page: int = 1,
    page_size: int = 36,
    with_missing: bool = True,
) -> dict:
    """
    Search -> quick title lookup (chips / sort ignored).
    Chip   -> that Caitlin auto-catalogue.
    All    -> the public catalogue query.
    """
    q = (query or "").strip()
    sort_by = "latest" if sort_by == "recent" else sort_by   # old "Recently Added" links
    flt = normalize_filter(filter_tag)
    hide = int(SettingsManager.current().hide_missing_posters)
    if q:
        cache_key = f"s:{media_type}:{q.casefold()}:{page}:{page_size}:{hide}:{int(with_missing)}"
    else:
        cache_key = f"b:{media_type}:{flt}:{sort_by}:{page}:{page_size}:{hide}"
    cached = _get_from_cache(_QUERY_CACHE, cache_key)
    if cached:
        return cached

    if q:
        out = await _quick_search(q, media_type, page, page_size)
        if page == 1 and with_missing:
            # Not-in-library matches follow the library hits, tagged red on the card.
            out["items"] = list(out["items"]) + await _missing_cards(q, media_type, out["items"])
    elif sort_by in OTT_SORTS:
        # Upcoming / Latest on OTT live in the sort menu, so the language chips and the
        # Movies / Series switch narrow them like any other list.
        out = await _ott_page(OTT_SORTS[sort_by], media_type, flt, sort_by, page, page_size)
    elif flt in OTT_FILTERS:
        # Old bookmarked links (?filter=ott_upcoming).
        out = await _ott_page(OTT_FILTERS[flt], media_type, "all", "latest" if sort_by == "latest" else "trending",
                              page, page_size)
    elif flt in _LANG_FILTER_BY_KEY:
        out = await _catalogue_page(flt, media_type, sort_by, page, page_size)
    else:
        out = await _browse_all(media_type, sort_by, page, page_size)

    _set_in_cache(_QUERY_CACHE, cache_key, out)
    return out


def _stream_summary(files: list[dict], title: str = "") -> dict:
    """Aggregate release attributes without exposing individual file names."""
    resolutions, cuts, visual, languages, subtitles = set(), set(), set(), set(), set()
    cam_files = 0
    from Backend.helper.stream_formatter import parse_filename
    from Backend.helper.low_quality import release_flags

    for file in files:
        name = str(file.get("name") or "")
        parsed = parse_filename(name)
        resolution = parsed.get("resolution") or file.get("quality")
        # Missing/unrecognised filename metadata is presented as SD in the
        # public library rather than leaving the resolution row blank.
        resolutions.add(str(resolution).strip() if resolution else "SD")
        if release_flags(file, title)[0]:
            cam_files += 1
        for edition in parsed.get("editions") or []:
            if edition.lower() == "imax":
                visual.add("IMAX")
            elif edition.lower() in {"uncut", "director's cut", "extended edition"}:
                cuts.add(edition)
        for tag in parsed.get("visualTags") or []:
            if tag in {"IMAX", "HDR", "HDR10", "HDR10+", "DV", "HLG", "10bit"}:
                visual.add(tag)
        languages.update(str(lang).strip() for lang in (parsed.get("languages") or []) if str(lang).strip())
        if parsed.get("subbed"):
            subtitles.add("Subbed")
        for key in ("subtitle_languages", "subtitles", "subtitle_langs"):
            values = file.get(key) or []
            if isinstance(values, str):
                values = [values]
            for value in values:
                label = (str(value.get("language") or value.get("lang") or value)
                         if isinstance(value, dict) else str(value))
                if label.strip():
                    subtitles.add(label.strip())

    return {
        "count": len(files),
        "resolutions": sorted(resolutions, key=lambda v: (0 if "2160" in v.lower() or "4k" in v.lower() else 1, v)),
        "cuts": sorted(cuts),
        "visual": sorted(visual),
        # CAMRip is only flagged when EVERY file is a theatrical rip; one good copy clears it.
        "theatrical": bool(files) and cam_files == len(files),
        "languages": sorted(languages),
        "subtitles": sorted(subtitles),
    }


async def _expected_episodes(imdb_id: str) -> list:
    """Released episodes known to Cinemeta: (season, episode, title, released_date, thumbnail)."""
    from datetime import datetime
    from Backend.helper.metadata.providers.cinemeta import cached_detail
    detail = await cached_detail(imdb_id, "tvSeries")
    today = datetime.utcnow().strftime("%Y-%m-%d")
    out = []
    for v in (detail or {}).get("videos") or []:
        try:
            sn, en = int(v.get("season")), int(v.get("episode"))
        except (TypeError, ValueError):
            continue
        if en <= 0 or sn < 0:
            continue
        released = str(v.get("released") or v.get("firstAired") or "")[:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", released) or released > today:
            continue
        out.append((sn, en, v.get("title") or v.get("name") or "", released, v.get("thumbnail") or "", v.get("runtime") or ""))
    return out


def _combined_rows(ep: dict, season: int, files: list, title: str) -> List[dict]:
    """One row per combined file label: 'Full' (whole season) or 'E01-E05'."""
    from Backend.helper.tv_coverage import _RANGE_RE

    groups: Dict[Any, list] = {}
    for f in files:
        m = _RANGE_RE.search(str((f or {}).get("quality") or ""))
        key = (int(m.group(1)), int(m.group(2))) if m else None
        groups.setdefault(key, []).append(f)
    rows = []
    for key, grp in groups.items():
        start, end = key if key else (None, None)
        rows.append({
            "season": season,
            "full": key is None,
            "start": start, "end": end,
            "label": "Full season" if key is None else f"E{start:02d}\u2013E{end:02d}",
            "title": f"Season {season} Combined",
            "released": ep.get("released") or "",
            "backdrop": resolve_cover_url(ep.get("episode_backdrop") or ""),
            "stream_summary": _stream_summary(grp, title),
        })
    return rows


def _row_covers(row: dict, episode: int) -> bool:
    return bool(row.get("full")) or (row.get("start") or 0) <= episode <= (row.get("end") or 0)


async def get_library_item_details(key: str) -> Optional[dict]:
    """
    Fetch comprehensive item detail for modal preview, including seasons,
    episodes, file codecs, stream urls, and deep links.
    key format: 'movie-{db_index}-{tmdb_id}' or 'tv-{db_index}-{tmdb_id}'
    """
    cached = _get_from_cache(_ITEM_CACHE, key)
    if cached:
        return cached

    parts = key.split("-")
    if len(parts) < 3:
        return None

    media_type = parts[0]
    try:
        db_index = int(parts[1])
        tmdb_id = int(parts[2])
    except ValueError:
        return None

    db_key = f"storage_{db_index}"
    if db_key not in db.dbs:
        return None

    col_name = "tv" if media_type in ("tv", "series") else "movie"
    doc = await db.dbs[db_key][col_name].find_one({"tmdb_id": tmdb_id})
    if not doc:
        return None
    # The public library only exposes what unauthenticated catalogue users can see.
    if (doc.get("visibility") or "public") != "public":
        return None

    title = doc.get("title_english") or doc.get("title") or "Unknown"
    imdb_id = doc.get("imdb_id") or ""
    poster = resolve_cover_url(doc.get("poster") or "")
    backdrop = resolve_cover_url(doc.get("backdrop") or "")

    stremio_type = "series" if col_name == "tv" else "movie"
    stremio_id = imdb_id or f"tmdb:{tmdb_id}"
    stremio_open_url = f"/open/stremio/{col_name}/{stremio_id}"
    nuvio_open_url = f"/open/nuvio/{col_name}/{stremio_id}"
    stremio_web_url = f"https://web.stremio.com/#/detail/{stremio_type}/{stremio_id}"

    result = {
        "key": key,
        "type": col_name,
        "tmdb_id": tmdb_id,
        "db_index": db_index,
        "imdb_id": imdb_id,
        "title": title,
        "original_title": doc.get("original_title"),
        "original_language": doc.get("original_language"),
        "release_year": doc.get("release_year"),
        "poster": poster,
        "backdrop": backdrop,
        "description": doc.get("description") or doc.get("overview") or "",
        "genres": doc.get("genres") or [],
        "rating": doc.get("rating"),
        "logo": resolve_cover_url(doc.get("logo") or ""),
        "runtime": doc.get("runtime"),
        "stremio_url": stremio_open_url,
        "nuvio_url": nuvio_open_url,
        "stremio_web_url": stremio_web_url,
        "imdb_url": f"https://www.imdb.com/title/{imdb_id}" if imdb_id else None,
        "tmdb_url": f"https://www.themoviedb.org/{'tv' if col_name == 'tv' else 'movie'}/{tmdb_id}",
        "in_library": True,
    }

    if col_name == "movie":
        raw_files = doc.get("telegram") or []
        summary = _stream_summary(raw_files, title)
        if imdb_id:
            subtitle_cursor = db.dbs["tracking"]["subtitles"].find(
                {"imdb_id": imdb_id, "media_type": "movie"},
                {"lang_label": 1, "lang_code": 1},
            )
            summary["subtitles"] = sorted({
                str(sub.get("lang_label") or sub.get("lang_code") or "Unknown")
                async for sub in subtitle_cursor
            } | set(summary["subtitles"]))
        result["stream_summary"] = summary
        result["cam_only"] = _cam_only(raw_files, title)
    else:
        seasons_data = []
        combined_rows: List[dict] = []
        subtitle_map = {}
        if imdb_id:
            subtitle_cursor = db.dbs["tracking"]["subtitles"].find(
                {"imdb_id": imdb_id, "media_type": "tv"},
                {"season": 1, "episode": 1, "lang_label": 1, "lang_code": 1},
            )
            async for sub in subtitle_cursor:
                key_pair = (sub.get("season"), sub.get("episode"))
                subtitle_map.setdefault(key_pair, set()).add(
                    str(sub.get("lang_label") or sub.get("lang_code") or "Unknown")
                )
        for s in (doc.get("seasons") or []):
            sn = s.get("season_number") or 0
            episodes_data = []
            for ep in (s.get("episodes") or []):
                en = ep.get("episode_number") or 0
                raw_files = ep.get("telegram") or []
                if sn == COMBINED_SEASON and en > COMBINED_EPISODE_BASE:
                    # Combined files are stored under Specials; they belong to season N.
                    combined_rows.extend(_combined_rows(ep, en - COMBINED_EPISODE_BASE, raw_files, title))
                    continue
                episode_summary = _stream_summary(raw_files, title)
                episode_summary["subtitles"] = sorted(
                    set(episode_summary["subtitles"]) | subtitle_map.get((sn, en), set())
                )
                episodes_data.append({
                    "n": en,
                    "title": ep.get("title") or f"Episode {en}",
                    "released": ep.get("released") or "",
                    "runtime": ep.get("runtime") or ep.get("duration") or "",
                    "backdrop": resolve_cover_url(ep.get("episode_backdrop") or ""),
                    "overview": ep.get("overview") or "",
                    "stream_summary": episode_summary,
                })
            episodes_data.sort(key=lambda ep: ep["n"])
            seasons_data.append({
                "n": sn,
                "title": s.get("title") or f"Season {sn}",
                "episodes": episodes_data,
            })
        # Released-but-missing episodes (from the metadata provider) are still listed,
        # flagged unavailable so the page can dim them.
        try:
            expected = await asyncio.wait_for(_expected_episodes(imdb_id), timeout=6) if imdb_id else []
        except Exception as exc:
            LOGGER.debug("[Library] expected-episode lookup skipped for %s: %s", key, exc)
            expected = []
        by_season = {sd["n"]: sd for sd in seasons_data}
        for sn, en, ep_title, released, thumb, ep_rt in expected:
            sd = by_season.get(sn)
            if sd is None:
                sd = {"n": sn, "title": "Specials" if sn == 0 else f"Season {sn}", "episodes": []}
                by_season[sn] = sd
                seasons_data.append(sd)
            existing = next((e for e in sd["episodes"] if e["n"] == en), None)
            if existing:
                if ep_rt and not existing.get("runtime"):
                    existing["runtime"] = ep_rt
                continue
            sd["episodes"].append({
                "n": en, "title": ep_title or f"Episode {en}", "released": released,
                "runtime": ep_rt,
                "backdrop": thumb, "overview": "", "available": False,
                "stream_summary": {},
            })
        # Combined files (full season / E01-E05 ranges) are listed on top of their own
        # season, and the episodes they contain are no longer reported as missing.
        for row in combined_rows:
            sd = by_season.get(row["season"])
            if sd is None:
                sd = {"n": row["season"], "title": f"Season {row['season']}", "episodes": []}
                by_season[row["season"]] = sd
                seasons_data.append(sd)
            sd.setdefault("combined", []).append(row)
        for sd in seasons_data:
            sd["episodes"].sort(key=lambda e: e["n"])
            packs = sd.get("combined") or []
            for e in sd["episodes"]:
                own = bool((e.get("stream_summary") or {}).get("count"))
                if not own and any(_row_covers(r, e["n"]) for r in packs):
                    e["available"] = True
                    e["via_combined"] = True
                e.setdefault("available", own)
            if packs:
                packs.sort(key=lambda r: (not r["full"], r["start"] or 0))
        seasons_data = [sd for sd in seasons_data if sd["episodes"] or sd.get("combined")]
        seasons_data.sort(key=lambda season: season["n"])
        try:
            from Backend.helper.tv_coverage import compute_coverage
            result["coverage"] = await asyncio.wait_for(compute_coverage({**doc, "db_index": db_index}), timeout=8)
        except Exception as exc:
            LOGGER.debug("[Library] coverage skipped for %s: %s", key, exc)
        # Series stream info lives on each episode row, not on the title hero,
        # so no title-wide summary is built (it re-parsed every file name).
        #----- Episode OTT dates from the stored sync (no TMDB calls)
        try:
            from Backend.helper.ott_radar import stored_episode_dates
            ott_dates = await stored_episode_dates(tmdb_id)
            for sd in seasons_data:
                for e in sd["episodes"]:
                    if ott_dates.get((sd["n"], e["n"])):
                        e["ott_date"] = ott_dates[(sd["n"], e["n"])]
        except Exception as exc:
            LOGGER.debug("[Library] episode OTT dates skipped for %s: %s", key, exc)
        result["seasons"] = seasons_data

    # Ongoing flag, next episode air date, upcoming OTT release (shown above stream info).
    try:
        from Backend.helper.library_status import get_status
        st = await asyncio.wait_for(get_status(col_name, tmdb_id), timeout=5)
        result["status"] = {k: v for k, v in st.items() if k in ("ongoing", "next_episode", "ott_release", "cinema_release", "in_theaters", "ott_released", "coming_soon")}
    except Exception as exc:
        LOGGER.debug("[Library] status skipped for %s: %s", key, exc)
        result["status"] = {}

    _set_in_cache(_ITEM_CACHE, key, result, ttl=300)
    return result
