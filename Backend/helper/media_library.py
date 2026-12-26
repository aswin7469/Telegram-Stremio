"""Combined library pagination and bounded bulk operations for the dashboard."""

import asyncio
import json
import re
import time
from datetime import datetime, timezone

from pymongo import DESCENDING
from pymongo.errors import OperationFailure

MAX_BATCH = 100
_LIBRARY_INDEX = [("updated_on", DESCENDING), ("_id", DESCENDING)]
_REINDEXING = set()


async def _rebuild_library_index(collection):
    key = collection.full_name
    if key in _REINDEXING:
        return
    _REINDEXING.add(key)
    try:
        await collection.create_index(_LIBRARY_INDEX)
    except Exception:
        pass
    finally:
        _REINDEXING.discard(key)
_COUNT_CACHE = {}
_COUNT_CACHE_MAX = 512
_COUNT_CACHE_TTL = 20.0
_COUNT_CACHE_LOCKS = {}


async def _cached_count(collection, query):
    """Keep repeated dashboard pagination from re-counting Atlas collections."""
    key = (id(collection.database.client), collection.full_name, json.dumps(query, sort_keys=True, default=str))
    now = time.monotonic()
    cached = _COUNT_CACHE.get(key)
    if cached and now - cached[0] < _COUNT_CACHE_TTL:
        return cached[1]
    # Lock per collection/query, not globally: a cold cache across many
    # storage databases must not serialize independent count operations.
    lock = _COUNT_CACHE_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        cached = _COUNT_CACHE.get(key)
        if cached and now - cached[0] < _COUNT_CACHE_TTL:
            return cached[1]
        if not query:
            count = await collection.estimated_document_count()
        else:
            count = await collection.count_documents(query, maxTimeMS=10000)
        if len(_COUNT_CACHE) >= _COUNT_CACHE_MAX:
            oldest = min(_COUNT_CACHE, key=lambda item: _COUNT_CACHE[item][0])
            _COUNT_CACHE.pop(oldest, None)
        _COUNT_CACHE[key] = (time.monotonic(), count)
        return count


def media_ref(item):
    if not isinstance(item, dict) or item.get("media_type") not in ("movie", "tv"):
        raise ValueError("Each item must specify movie or tv.")
    values = {}
    for field in ("tmdb_id", "db_index"):
        value = item.get(field)
        if isinstance(value, bool) or not re.fullmatch(r"-?\d+", str(value)):
            raise ValueError(f"{field} must be an integer.")
        values[field] = int(value)
    if values["tmdb_id"] == 0 or values["db_index"] < 1:
        raise ValueError("A nonzero title ID and positive database index are required.")
    return {"media_type": item["media_type"], **values}


def ref_key(item):
    return item["media_type"], item["db_index"], item["tmdb_id"]


def normalize_batch(payload):
    action = payload.get("action")
    if action not in ("delete", "add_to_catalogs"):
        raise ValueError("Choose delete or add_to_catalogs.")
    items = payload.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH:
        raise ValueError(f"Select between 1 and {MAX_BATCH} titles.")
    refs = {}
    for item in items:
        ref = media_ref(item)
        refs[ref_key(ref)] = ref
    if action == "delete" and payload.get("confirm_delete") is not True:
        raise ValueError("Confirm deletion of the titles and their backing Telegram messages.")
    catalogs = payload.get("catalog_ids") or []
    if action == "add_to_catalogs":
        if not isinstance(catalogs, list) or not 1 <= len(catalogs) <= 20:
            raise ValueError("Select between 1 and 20 catalogues.")
        if any(not isinstance(c, str) or not re.fullmatch(r"[0-9a-fA-F]{24}", c) for c in catalogs):
            raise ValueError("Invalid catalogue ID.")
        catalogs = [c.lower() for c in catalogs]
    return action, list(refs.values()), list(dict.fromkeys(catalogs)) if action == "add_to_catalogs" else []


def search_clause(search):
    """Same matching rules as the public /library search.

    * ``tt1234567``  -> IMDb id
    * 4 digits       -> release year (or TMDB id for other numbers)
    * words          -> every word must appear in the title / English title /
                        original title, in any order (so "dark knight batman" works)
    """
    q = (search or "").strip()
    if not q:
        return None
    if re.fullmatch(r"tt\d{5,}", q, re.I):
        return {"imdb_id": q.lower()}
    if q.isdigit():
        n = int(q)
        if len(q) == 4 and 1880 <= n <= 2100:
            return {"$or": [{"release_year": n}, {"release_year": q}]}
        return {"tmdb_id": n}
    words = q.split()[:8]
    return {"$or": [
        {"$and": [{field: {"$regex": re.escape(w), "$options": "i"}} for w in words]}
        for field in ("title", "title_english", "original_title")
    ]}


def library_filter(search="", custom=False, missing_poster=False, review=False):
    """Build a Mongo filter for the media library, including generated placeholders."""
    clauses = []
    if custom:
        clauses.append({"tmdb_id": {"$lt": 0}})
    match = search_clause(search)
    if match:
        clauses.append(match)
    if review:
        clauses.append({"needs_review": {"$exists": True, "$ne": None}})
    if missing_poster:
        # Caitlin's generated gradient covers are not real posters. Match both
        # the stored relative path and its resolved absolute URL form.
        clauses.append({"$or": [
            {"poster": {"$exists": False}},
            {"poster": None},
            {"poster": ""},
            {"poster": {"$regex": r"/api/image\?", "$options": "i"}},
        ]})
    if not clauses:
        return {}
    return clauses[0] if len(clauses) == 1 else {"$and": clauses}


def _search_rank(doc, q):
    """Exact title first, then prefix, then word-start, then anywhere; popular first."""
    needle = q.strip().casefold()
    best = 3
    for field in ("title_english", "title", "original_title"):
        t = str(doc.get(field) or "").casefold()
        if not t:
            continue
        if t == needle:
            best = min(best, 0)
        elif t.startswith(needle):
            best = min(best, 1)
        elif re.search(r"\b" + re.escape(needle), t):
            best = min(best, 2)
    try:
        pop = float(doc.get("popularity") or 0)
    except (TypeError, ValueError):
        pop = 0.0
    return best, -pop


_SEARCH_CAP = 60          # matches kept per storage collection
_SEARCH_TOTAL_CAP = 300   # matches ranked per query
_SEARCH_CACHE = {}
_SEARCH_TTL = 30.0


async def _search_library(db, sources, query, search, media_type, page, page_size, projection):
    """Relevance-ranked title search.

    Browsing relies on the (updated_on, _id) index, but a text filter cannot use
    it: forcing that index made MongoDB walk the whole collection in sort order,
    and the per-database count_documents scanned everything a second time.
    Search therefore runs one bounded, unsorted, parallel lookup per collection
    and ranks the (few) hits here.
    """
    key = (json.dumps(query, sort_keys=True, default=str), media_type, tuple(sorted((i, k) for i, k, _ in sources)))
    hit = _SEARCH_CACHE.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < _SEARCH_TTL:
        ranked = hit[1]
    else:
        # Ranking needs these even when the list projection excludes nothing about them.
        proj = dict(projection) if projection else None

        async def one(source):
            db_index, kind, collection = source
            try:
                cursor = collection.find(query, proj).limit(_SEARCH_CAP).max_time_ms(8000)
                docs = await cursor.to_list(length=_SEARCH_CAP)
            except Exception as exc:
                from Backend.logger import LOGGER
                LOGGER.warning(f"[MediaLibrary] search failed in storage_{db_index}/{kind}: {exc}")
                return []
            return [(doc, db_index, kind) for doc in docs]

        found = [row for rows in await asyncio.gather(*(one(src) for src in sources)) for row in rows]
        seen, ranked = set(), []
        for doc, db_index, kind in sorted(found, key=lambda r: _search_rank(r[0], search)):
            ident = (kind, doc.get("tmdb_id"), db_index)
            if ident in seen:
                continue
            seen.add(ident)
            ranked.append((doc, db_index, kind))
        ranked = ranked[:_SEARCH_TOTAL_CAP]
        if len(_SEARCH_CACHE) > 64:
            _SEARCH_CACHE.pop(next(iter(_SEARCH_CACHE)))
        _SEARCH_CACHE[key] = (now, ranked)

    total = len(ranked)
    total_pages = (total + page_size - 1) // page_size
    page = max(1, min(page, total_pages or 1))
    items = []
    for doc, db_index, kind in ranked[(page - 1) * page_size: page * page_size]:
        item = {**doc, "db_index": db_index, "media_type": kind, "catalog_tags": []}
        item.pop("_id", None)
        items.append(item)
    return items, total, total_pages, page


def _sort_key(doc, index, media_type):
    date = doc.get("updated_on")
    if isinstance(date, datetime):
        stamp = date.replace(tzinfo=timezone.utc).timestamp() if date.tzinfo is None else date.timestamp()
    else:
        stamp = float("-inf")
    return stamp, str(doc.get("_id", "")), index, media_type


async def _catalog_tags_for(db, refs):
    """Catalogues containing any of ``refs``, with only the matching items returned.

    Auto catalogues keep every title in one document, so never ship those arrays
    to the app: let MongoDB filter them and send back just the page's entries.
    """
    branches = [
        {"items": {"$elemMatch": {"tmdb_id": r["tmdb_id"], "db_index": r["db_index"], "media_type": r["media_type"]}}}
        for r in refs
    ]
    conditions = [
        {"$and": [
            {"$eq": ["$$this.tmdb_id", r["tmdb_id"]]},
            {"$eq": ["$$this.db_index", r["db_index"]]},
            {"$eq": ["$$this.media_type", r["media_type"]]},
        ]}
        for r in refs
    ]
    pipeline = [
        {"$match": {"$or": branches}},
        {"$project": {
            "name": 1,
            "items": {"$filter": {"input": {"$ifNull": ["$items", []]}, "cond": {"$or": conditions}}},
        }},
    ]
    return await db.dbs["tracking"]["custom_catalogs"].aggregate(pipeline, maxTimeMS=4000).to_list(None)


async def list_library(db, media_type="all", page=1, page_size=24, search="", custom=False, projection=None, missing_poster=False, review=False):
    """Return one globally sorted page without serial MongoDB cursor round-trips.

    Each storage collection is already indexed by (updated_on, _id). Fetching
    only the first ``skip + page_size`` documents from each source in parallel
    is sufficient to compute the requested page of the global merge.
    """
    if media_type not in ("all", "movie", "tv"):
        raise ValueError("Type must be all, movie or tv.")

    query = library_filter(search, custom, missing_poster, review)
    types = ("movie", "tv") if media_type == "all" else (media_type,)
    sources = [
        (int(key[8:]), kind, storage[kind])
        for key, storage in db.dbs.items()
        if key.startswith("storage_")
        for kind in types
    ]
    if not sources:
        return {
            "items": [], "total_count": 0, "current_page": 1,
            "total_pages": 0, "databases_checked": [],
            **({"movies": []} if media_type == "movie" else {}),
            **({"tv_shows": []} if media_type == "tv" else {}),
        }

    searching = bool((search or "").strip())
    if searching:
        items, total, total_pages, page = await _search_library(
            db, sources, query, search, media_type, page, page_size, projection)
        source_docs, skip, merged = [], 0, []
        count_started = query_started = time.monotonic()
    else:
        count_started = time.monotonic()
        counts = await asyncio.gather(*(_cached_count(collection, query) for _, _, collection in sources))
        total = sum(counts)
        total_pages = (total + page_size - 1) // page_size
        page = max(1, min(page, total_pages or 1))
        skip = (page - 1) * page_size

    if not searching:
        # To produce a global page, no source can contribute an item ranked below
        # its own first (skip + page_size) records. Fetch that bounded prefix in
        # parallel, rather than awaiting one document at a time from the winning
        # cursor (which caused dozens of sequential network round-trips).
        fetch_limit = skip + page_size
        query_started = time.monotonic()

        async def fetch_source(source):
            db_index, kind, collection = source
            cursor = (
                collection.find(query, projection)
                .sort([("updated_on", -1), ("_id", -1)])
                .hint(_LIBRARY_INDEX)
                .skip(0)
                .limit(fetch_limit)
                .batch_size(min(fetch_limit, 100))
                .max_time_ms(20000)
            )
            try:
                return await cursor.to_list(length=fetch_limit)
            except OperationFailure as exc:
                # Recover automatically when the expected compound index is absent.
                from Backend.logger import LOGGER
                LOGGER.warning(
                    f"[MediaLibrary] storage_{db_index}/{kind} cannot use the updated_on/_id index "
                    f"({exc}); rebuilding it before retrying."
                )
                await _rebuild_library_index(collection)
                retry = (
                    collection.find(query, projection)
                    .sort([("updated_on", -1), ("_id", -1)])
                    .hint(_LIBRARY_INDEX)
                    .skip(0)
                    .limit(fetch_limit)
                    .batch_size(min(fetch_limit, 100))
                    .max_time_ms(20000)
                )
                try:
                    return await retry.to_list(length=fetch_limit)
                except OperationFailure:
                    # A server may reject the hint while an index is still building;
                    # allow MongoDB to choose a usable plan rather than returning 500.
                    fallback = (
                        collection.find(query, projection)
                        .sort([("updated_on", -1), ("_id", -1)])
                        .skip(0)
                        .limit(fetch_limit)
                        .batch_size(min(fetch_limit, 100))
                        .max_time_ms(20000)
                    )
                    return await fallback.to_list(length=fetch_limit)
            finally:
                await cursor.close()

        source_docs = await asyncio.gather(*(fetch_source(source) for source in sources))

        # The per-source lists are already sorted by MongoDB. Sorting the bounded
        # combined prefix is inexpensive and keeps tie-breaking deterministic.
        merged = []
        for (db_index, kind, _), documents in zip(sources, source_docs):
            for doc in documents:
                merged.append((
                    _sort_key(doc, db_index, kind), db_index, kind, doc
                ))
        merged.sort(key=lambda entry: entry[0], reverse=True)

        items = []
        for _, db_index, kind, doc in merged[skip:skip + page_size]:
            item = {**doc, "db_index": db_index, "media_type": kind}
            item.pop("_id", None)
            item["catalog_tags"] = []
            items.append(item)

        from Backend.logger import LOGGER
        LOGGER.debug(
            "[MediaLibrary] query phases count=%.3fs fetch=%.3fs sources=%d fetched=%d",
            query_started - count_started,
            time.monotonic() - query_started,
            len(sources),
            sum(len(docs) for docs in source_docs),
        )

    if items:
        refs = [media_ref(item) for item in items]
        by_ref = {ref_key(item): item for item in items}
        enrich_started = time.monotonic()
        try:
            catalogs = await asyncio.wait_for(_catalog_tags_for(db, refs), timeout=4)
            for catalog in catalogs:
                for ref in catalog.get("items", []):
                    item = by_ref.get((ref.get("media_type"), ref.get("db_index"), ref.get("tmdb_id")))
                    if item is not None:
                        tag = {"id": str(catalog["_id"]), "name": catalog.get("name") or "Catalogue"}
                        if tag not in item["catalog_tags"]:
                            item["catalog_tags"].append(tag)
        except Exception as exc:
            LOGGER.warning(f"[MediaLibrary] Catalogue tag enrichment skipped: {type(exc).__name__}: {exc}")
        spent = time.monotonic() - enrich_started
        if spent > 2:
            LOGGER.warning(f"[MediaLibrary] catalogue tag enrichment took {spent:.2f}s")

    result = {
        "items": items,
        "total_count": total,
        "current_page": page,
        "total_pages": total_pages,
        "databases_checked": sorted({index for index, _, _ in sources}),
    }
    if media_type != "all":
        result["movies" if media_type == "movie" else "tv_shows"] = items
    return result


async def bulk_library(db, payload, delete_one, add_one):
    _SEARCH_CACHE.clear()
    action, refs, catalog_ids = normalize_batch(payload)
    # Validate the whole request before making any changes.
    catalogs = []
    for catalog_id in catalog_ids:
        catalog = await db.get_custom_catalog(catalog_id)
        if not catalog or catalog.get("auto"):
            raise ValueError("Select existing custom catalogues only.")
        catalogs.append(catalog)
    if len(catalogs) > 1 and any(c.get("exclusive") for c in catalogs):
        raise ValueError("An exclusive catalogue cannot be combined with other catalogues.")

    results = []
    for ref in refs:
        completed_catalogs = []
        try:
            if f"storage_{ref['db_index']}" not in db.dbs:
                raise ValueError("The selected database is no longer available.")
            doc = await db.get_document(ref["media_type"], ref["tmdb_id"], ref["db_index"])
            if not doc:
                raise ValueError("Title no longer exists; refresh the library.")
            if action == "delete":
                await delete_one(ref["tmdb_id"], ref["db_index"], ref["media_type"])
            else:
                exclusive = doc.get("exclusive_catalog_id")
                if exclusive and any(c != exclusive for c in catalog_ids):
                    raise ValueError("Remove this title from its exclusive catalogue before assigning another.")
                for catalog_id in catalog_ids:
                    await add_one(catalog_id, ref)
                    completed_catalogs.append(catalog_id)
            results.append({**ref, "ok": True, "catalog_ids": completed_catalogs})
        except Exception as exc:
            results.append(
                {
                    **ref,
                    "ok": False,
                    "error": str(getattr(exc, "detail", None) or exc),
                    "catalog_ids": completed_catalogs,
                }
            )
    succeeded = sum(result["ok"] for result in results)
    return {"results": results, "succeeded": succeeded, "failed": len(results) - succeeded}
