"""OTT Radar integration for Caitlin.

Release rule: a title counts as released (or upcoming) as soon as it is on OTT in
ANY country, dated by the EARLIEST digital release worldwide. TMDB supplies the
per-country digital dates and flatrate providers; when a Trakt API key is set,
Trakt's release dates / episode air times are merged in for better accuracy
(India especially). Movies, series and K-dramas are all tracked. Discovery is
independent of Caitlin's indexed library; indexed records are enriched when available.
"""
from __future__ import annotations

import asyncio
import difflib
import html
import re
import time
from datetime import date, datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

from Backend import db
from Backend.helper import trakt as trakt_api
from Backend.helper.metadata import tmdb_api_key
from Backend.logger import LOGGER

IST = ZoneInfo("Asia/Kolkata")
TMDB_BASE = "https://api.themoviedb.org/3"
_CACHE = {}
_CACHE_TTL = 600
_watch_task = None


def today_ist() -> date:
    return datetime.now(IST).date()


def _escape(value) -> str:
    return html.escape(str(value or ""))


def _short_date(value: str) -> str:
    try:
        return date.fromisoformat(value).strftime("%a, %d %b")
    except Exception:
        return value or "Date TBA"


def _cache_get(key):
    entry = _CACHE.get(key)
    if entry and time.monotonic() - entry[0] < _CACHE_TTL:
        return entry[1]
    if entry:
        _CACHE.pop(key, None)
    return None


async def tmdb(path: str, **params) -> dict:
    api_key = tmdb_api_key()
    if not api_key:
        return {}
    key = (path, tuple(sorted(params.items())))
    cached = _cache_get(key)
    if cached is not None:
        return cached
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=8.0)) as client:
            response = await client.get(
                f"{TMDB_BASE}{path}",
                params={"api_key": api_key, **params},
            )
        data = response.json() if response.status_code == 200 else {}
        if data:
            if len(_CACHE) > 500:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[key] = (time.monotonic(), data)
        return data
    except Exception as exc:
        LOGGER.warning(f"[OTT Radar] TMDB request failed for {path}: {exc}")
        return {}


def _providers_by_region(detail: dict) -> dict:
    results = (detail.get("watch/providers") or {}).get("results") or {}
    out = {}
    for code, region in results.items():
        names = list(dict.fromkeys(
            str(item.get("provider_name") or "").strip()
            for item in (region or {}).get("flatrate", []) or []
            if item.get("provider_name")
        ))
        if names:
            out[code] = names
    return out


def _india_providers(detail: dict) -> list[str]:
    return _providers_by_region(detail).get("IN", [])


def _any_providers(detail: dict) -> tuple[list[str], str]:
    """Flatrate providers: India's when available, else the first region that has any."""
    regions = _providers_by_region(detail)
    if "IN" in regions:
        return regions["IN"], "IN"
    for code, names in regions.items():
        return names, code
    return [], ""


_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _tmdb_digital_dates(release_dates: dict) -> dict:
    """{region: [dates]} of TMDB digital (type 4) releases from a release_dates payload."""
    out = {}
    for country in (release_dates or {}).get("results", []) or []:
        code = country.get("iso_3166_1") or ""
        for item in country.get("release_dates", []) or []:
            value = str(item.get("release_date") or "")[:10]
            if item.get("type") == 4 and _DATE_RE.fullmatch(value):
                out.setdefault(code, []).append(value)
    return out


async def _earliest_digital(release_dates: dict, imdb_id: str = "", tmdb_id=None) -> tuple:
    """Earliest digital release worldwide as (date, region); TMDB merged with Trakt."""
    merged = {c: list(v) for c, v in _tmdb_digital_dates(release_dates).items()}
    if trakt_api.enabled():
        ref = await trakt_api.resolve("movie", tmdb_id, imdb_id)
        for code, dates in (await trakt_api.movie_digital_dates(ref)).items():
            merged.setdefault(code, []).extend(dates)
    best = None
    for code, dates in merged.items():
        for d in dates:
            if best is None or d < best[0]:
                best = (d, code)
    return best if best else (None, None)


async def _refine_episodes(detail: dict, imdb_id: str, tmdb_id) -> tuple:
    """(next_episode, last_episode) dicts with the earliest known air date.

    TMDB's episodes are the base; Trakt's IST air dates fill gaps and, for the same
    episode, the earlier of the two dates wins.
    """
    def from_tmdb(ep):
        ep = ep or {}
        date = str(ep.get("air_date") or "")[:10]
        if not _DATE_RE.fullmatch(date):
            return None
        return {"date": date, "season": ep.get("season_number"),
                "episode": ep.get("episode_number"), "title": ep.get("name") or ""}

    nxt, last = from_tmdb(detail.get("next_episode_to_air")), from_tmdb(detail.get("last_episode_to_air"))
    if trakt_api.enabled():
        ref = await trakt_api.resolve("tv", tmdb_id, imdb_id)
        extra = await trakt_api.show_episodes(ref)

        def merge(base, other):
            if not other:
                return base
            if not base:
                return other
            same = (base["season"], base["episode"]) == (other["season"], other["episode"])
            if same and other["date"] < base["date"]:
                return {**base, "date": other["date"]}
            return base

        nxt, last = merge(nxt, extra.get("next")), merge(last, extra.get("last"))
    return nxt, last


async def title_status(media_type: str, tmdb_id: int) -> dict:
    kind = "tv" if media_type in ("tv", "series") else "movie"
    detail = await tmdb(
        f"/{kind}/{int(tmdb_id)}",
        append_to_response="watch/providers,release_dates,external_ids" if kind == "movie"
        else "watch/providers,external_ids",
    )
    if not detail:
        return {}
    providers, _region = _any_providers(detail)
    imdb = detail.get("imdb_id") or (detail.get("external_ids") or {}).get("imdb_id") or ""
    release_date = None
    if kind == "movie":
        release_date, _ = await _earliest_digital(detail.get("release_dates") or {}, imdb, tmdb_id)
    else:
        nxt, last = await _refine_episodes(detail, imdb, tmdb_id)
        value = str(
            (nxt or {}).get("date") or (last or {}).get("date") or detail.get("first_air_date") or ""
        )[:10]
        if providers and _DATE_RE.fullmatch(value):
            release_date = value

    today = today_ist().isoformat()
    if providers:
        state = "streaming"
    elif release_date and release_date <= today:
        state = "released"
    elif release_date:
        state = "scheduled"
    else:
        state = "unknown"
    return {
        "detail": detail,
        "title": detail.get("title") or detail.get("name") or "",
        "date": release_date,
        "providers": providers,
        "state": state,
        "media_type": kind,
    }


async def _indexed_doc(kind: str, tmdb_id: int):
    located = await db.find_media_doc(kind, int(tmdb_id))
    if not located:
        return None
    doc, db_index = located
    doc = dict(doc)
    doc["db_index"] = db_index
    doc["media_type"] = "tv" if kind == "tv" else "movie"
    return doc


# Supported release languages: Hollywood (English), the Indian industries and
# Korean (K-dramas). TMDB's language filter accepts pipe-separated OR values.
OTT_LANGUAGES = "en|hi|ml|ta|te|kn|bn|mr|gu|pa|or|as|ko"
_LANG_SET = set(OTT_LANGUAGES.split("|"))


async def _movie_candidates(lo: str, hi: str) -> list[dict]:
    """Digital premieres in the window: India-region discovery plus a worldwide pass.

    The worldwide pass (no region) catches titles whose earliest OTT release is in
    another country; the true earliest date is computed per title afterwards.
    """
    base = {"with_release_type": 4, "with_original_language": OTT_LANGUAGES,
            "sort_by": "popularity.desc", "release_date.gte": lo, "release_date.lte": hi}
    jobs = [tmdb("/discover/movie", region="IN", page=page, **base) for page in range(1, 11)]
    jobs += [tmdb("/discover/movie", page=page, **base) for page in range(1, 6)]
    found = {}
    for data in await asyncio.gather(*jobs):
        for item in data.get("results", []) or []:
            found[int(item.get("id") or 0)] = item
    return [item for mid, item in found.items() if mid]


async def _series_candidates(lo: str, hi: str) -> list[dict]:
    """Active shows on OTT anywhere (India, Korea, US), including K-dramas.

    Not limited to first_air_date: ongoing shows whose new episodes premiere now
    are included. Actual episode dates are checked against last/next episode below.
    """
    jobs = [
        tmdb(
            "/discover/tv",
            watch_region="IN",
            with_watch_monetization_types="flatrate",
            with_original_language=OTT_LANGUAGES,
            sort_by="popularity.desc",
            page=page,
        )
        for page in range(1, 11)
    ]
    # Worldwide OTT: shows with an episode in the window on Korean / US streamers.
    # K-dramas are tracked explicitly, whether or not an Indian platform carries them.
    for region, langs in (("KR", "ko"), ("US", "en|ko|hi")):
        jobs.extend(
            tmdb(
                "/discover/tv",
                watch_region=region,
                with_watch_monetization_types="flatrate",
                with_original_language=langs,
                sort_by="popularity.desc",
                page=page,
                **{"air_date.gte": lo, "air_date.lte": hi},
            )
            for page in range(1, 4)
        )
    jobs.extend(tmdb("/tv/on_the_air", page=page) for page in range(1, 3))
    found = {}
    for data in await asyncio.gather(*jobs):
        for item in data.get("results", []) or []:
            mid = int(item.get("id") or 0)
            if mid and str(item.get("original_language") or "").lower() in _LANG_SET:
                found[mid] = item
    return list(found.values())


def _tmdb_doc(detail: dict, kind: str, tmdb_id: int) -> dict:
    """Build a lightweight title record when the title is not in Caitlin's index."""
    if not detail:
        return {}
    return {
        "tmdb_id": int(tmdb_id),
        "imdb_id": detail.get("imdb_id") or "",
        "media_type": "tv" if kind == "tv" else "movie",
        "title": detail.get("title") or detail.get("name") or "",
        "release_year": str(detail.get("release_date") or detail.get("first_air_date") or "")[:4],
        "poster": f"https://image.tmdb.org/t/p/w500{detail['poster_path']}" if detail.get("poster_path") else "",
        "backdrop": f"https://image.tmdb.org/t/p/w1280{detail['backdrop_path']}" if detail.get("backdrop_path") else "",
        "description": detail.get("overview") or "",
        "rating": detail.get("vote_average") or 0,
        "original_language": detail.get("original_language") or "",
        "genres": [g.get("name") for g in detail.get("genres") or [] if g.get("name")],
        "seasons": [],
        "_ott_unindexed": True,
    }


def _lite_from_doc(doc: dict, kind: str) -> dict:
    """Slim copy of an indexed doc (no file lists) for the DB cache."""
    if not doc or not doc.get("tmdb_id"):
        return {}
    return {
        "tmdb_id": int(doc["tmdb_id"]), "imdb_id": doc.get("imdb_id") or "",
        "media_type": "tv" if kind == "tv" else "movie",
        "title": doc.get("title") or doc.get("name") or "",
        "release_year": doc.get("release_year") or "",
        "poster": doc.get("poster") or "", "backdrop": doc.get("backdrop") or "",
        "description": doc.get("description") or doc.get("overview") or "",
        "rating": doc.get("rating") or 0, "genres": list(doc.get("genres") or [])[:6],
        "original_language": doc.get("original_language") or "",
        "seasons": [], "_ott_unindexed": True,
    }


async def _compute_week_releases(upcoming: bool = False) -> list[dict]:
    """Live lookup (slow). Callers use get_week_releases(), which reads the DB copy.

    A title is "released" once it is on OTT in any country and "upcoming" while
    no country has it yet; its date is the EARLIEST digital release worldwide.

    Movies: TMDB digital (type 4) dates across all countries, merged with Trakt.
    Series (incl. K-dramas): latest/next episode air date, Trakt-refined, for
    shows with a flatrate provider in any country.
    Indexed records are used when available; otherwise a lightweight TMDB record
    keeps the release visible without implying that a playable file is indexed.
    """
    today = today_ist()
    lo, hi = _window(upcoming)

    movies, shows = await asyncio.gather(
        _movie_candidates(lo, hi),
        _series_candidates(lo, hi),
    )
    semaphore = asyncio.Semaphore(8)
    results = []

    async def add_movie(item):
        mid = int(item.get("id") or 0)
        if not mid:
            return
        async with semaphore:
            dates_payload, doc, movie_detail = await asyncio.gather(
                tmdb(f"/movie/{mid}/release_dates"),
                _indexed_doc("movie", mid),
                tmdb(f"/movie/{mid}"),
            )
            lite = _tmdb_doc(movie_detail, "movie", mid) or _lite_from_doc(doc, "movie")
            if not doc:
                doc = lite
            if not doc:
                return
            release, region = await _earliest_digital(
                dates_payload, (movie_detail or {}).get("imdb_id") or doc.get("imdb_id") or "", mid,
            )
        if not release or not (lo <= release <= hi):
            return
        if not upcoming and release > today.isoformat():
            return
        results.append({"doc": doc, "lite": lite, "date": release, "media_type": "movie", "region": region})

    async def add_show(item):
        mid = int(item.get("id") or 0)
        if not mid:
            return
        async with semaphore:
            doc, detail = await asyncio.gather(
                _indexed_doc("tv", mid),
                tmdb(f"/tv/{mid}", append_to_response="watch/providers,external_ids"),
            )
            if not detail:
                return
            lite = _tmdb_doc(detail, "tv", mid)
            if not doc:
                doc = lite
            if not doc:
                return
            # Only titles streaming on a flatrate provider somewhere.
            providers, region = _any_providers(detail)
            if not providers:
                return
            imdb = (detail.get("external_ids") or {}).get("imdb_id") or ""
            nxt, last = await _refine_episodes(detail, imdb, mid)

        episode = (nxt if upcoming else last) or {}
        release = str(episode.get("date") or "")
        # A newly premiering show may not have a next episode populated yet.
        if upcoming and not release and not last:
            release = str(detail.get("first_air_date") or "")[:10]
        if not _DATE_RE.fullmatch(release):
            return
        if not (lo <= release <= hi):
            return
        if not upcoming and release > today.isoformat():
            return

        results.append({
            "doc": doc,
            "lite": lite,
            "date": release,
            "media_type": "tv",
            "region": region,
            "season_number": episode.get("season"),
            "episode_number": episode.get("episode"),
            "episode_name": episode.get("title") or "",
            # No episode has aired yet: a premiere, not an ongoing series.
            "premiere": not last,
        })

    await asyncio.gather(
        *(add_movie(item) for item in movies),
        *(add_show(item) for item in shows),
    )
    # A title can appear in both TMDB feeds; retain its nearest matching episode.
    unique = {}
    for item in results:
        key = (item["media_type"], int(item["doc"].get("tmdb_id") or 0))
        previous = unique.get(key)
        if previous is None or (
            upcoming and item["date"] < previous["date"]
        ) or (
            not upcoming and item["date"] > previous["date"]
        ):
            unique[key] = item
    results = list(unique.values())
    results.sort(key=lambda item: (item["date"], (item["doc"].get("title") or "").lower()))
    return results


# ---------------------------------------------------------------------------
# DB-backed OTT lists
#
# The TMDB lookups above take many seconds, so they never run on a request path.
# A background loop refreshes both lists into tracking.ott_cache every
# OTT_REFRESH_SECONDS; catalogues, the library filters and the bot read the stored
# copy (plus a cheap local lookup of which titles are indexed right now).
# ---------------------------------------------------------------------------
OTT_REFRESH_SECONDS = 3600
_KINDS = {True: "upcoming", False: "week"}
_refresh_task = None
_refresh_lock = asyncio.Lock()
_HYDRATED: dict = {}
_HYDRATED_TTL = 60


def _window(upcoming: bool) -> tuple[str, str]:
    today = today_ist()
    if upcoming:
        return (today + timedelta(days=1)).isoformat(), (today + timedelta(days=30)).isoformat()
    return (today - timedelta(days=7)).isoformat(), today.isoformat()


async def _cache_collection():
    return db.dbs["tracking"]["ott_cache"]


def _light(entry: dict) -> Optional[dict]:
    lite = entry.get("lite") or {}
    if not lite.get("tmdb_id"):
        return None
    return {
        "media_type": entry.get("media_type"), "date": entry.get("date"),
        "tmdb_id": int(lite["tmdb_id"]), "lite": lite,
        "season_number": entry.get("season_number"), "episode_number": entry.get("episode_number"),
        "episode_name": entry.get("episode_name") or "", "premiere": bool(entry.get("premiere")),
        "region": entry.get("region") or "",
    }


async def refresh_ott_cache(upcoming: Optional[bool] = None) -> dict:
    """Rebuild the stored list(s) from TMDB. Keeps the previous copy if TMDB returns nothing."""
    out = {}
    async with _refresh_lock:
        for flag in ((True, False) if upcoming is None else (upcoming,)):
            kind = _KINDS[flag]
            try:
                live = await _compute_week_releases(upcoming=flag)
            except Exception as exc:
                LOGGER.warning(f"[OTT Radar] {kind} refresh failed: {exc}")
                continue
            entries = [e for e in (_light(r) for r in live) if e]
            if not entries:
                LOGGER.warning(f"[OTT Radar] {kind} refresh returned nothing; keeping the stored copy")
                continue
            coll = await _cache_collection()
            await coll.update_one(
                {"_id": kind},
                {"$set": {"entries": entries, "updated_at": datetime.utcnow()}},
                upsert=True,
            )
            await _remember_dates(entries)
            out[kind] = len(entries)
        _HYDRATED.clear()
    if out:
        LOGGER.info(f"[OTT Radar] Stored OTT lists: {out}")
        # Drop in-memory copies built from the old lists.
        try:
            from Backend.helper.library import _OTT_CACHE, _QUERY_CACHE
            _OTT_CACHE.clear()
            _QUERY_CACHE.clear()
        except Exception:
            pass
        try:
            from Backend.pyrofork.plugins.ott_radar import _RELEASE_CACHE
            _RELEASE_CACHE.clear()
        except Exception:
            pass
    return out


#----- Release dates seen by the sync, kept after a title leaves the week/upcoming lists
_DATES: tuple[float, dict] = (0.0, {})
_DATES_TTL = 300


def _date_key(media_type, tmdb_id, season=None, episode=None) -> str:
    if media_type in ("tv", "series"):
        return f"tv:{int(tmdb_id)}:{int(season)}:{int(episode)}"
    return f"movie:{int(tmdb_id)}"


def _entry_dates(entries: list) -> dict:
    out = {}
    for e in entries or []:
        try:
            out[_date_key(e.get("media_type"), e["tmdb_id"], e.get("season_number"),
                          e.get("episode_number"))] = str(e["date"])
        except (KeyError, TypeError, ValueError):
            continue
    return out


async def _remember_dates(entries: list) -> None:
    global _DATES
    dates = _entry_dates(entries)
    if not dates:
        return
    try:
        await (await _cache_collection()).update_one(
            {"_id": "dates"}, {"$set": {f"d.{k}": v for k, v in dates.items()}}, upsert=True)
        _DATES = (0.0, {})
    except Exception as exc:
        LOGGER.warning(f"[OTT Radar] Could not store release dates: {exc}")


async def stored_dates() -> dict:
    """{key: date} from the DB only; never calls TMDB or Trakt."""
    global _DATES
    if _DATES[0] and time.monotonic() - _DATES[0] < _DATES_TTL:
        return _DATES[1]
    dates: dict = {}
    try:
        coll = await _cache_collection()
        dates.update((await coll.find_one({"_id": "dates"}) or {}).get("d") or {})
        for kind in _KINDS.values():
            dates.update(_entry_dates((await coll.find_one({"_id": kind}) or {}).get("entries")))
    except Exception as exc:
        LOGGER.debug(f"[OTT Radar] Could not read stored dates: {exc}")
        return _DATES[1]
    _DATES = (time.monotonic(), dates)
    return dates


async def stored_release_date(media_type: str, tmdb_id, season=None, episode=None) -> Optional[str]:
    try:
        key = _date_key(media_type, tmdb_id, season, episode)
    except (TypeError, ValueError):
        return None
    return (await stored_dates()).get(key)


async def stored_episode_dates(tmdb_id) -> dict:
    """{(season, episode): date} for one series."""
    prefix = f"tv:{tmdb_id}:"
    return {tuple(int(x) for x in k[len(prefix):].split(":")): v
            for k, v in (await stored_dates()).items() if k.startswith(prefix)}


async def _hydrate_entries(entries: list[dict]) -> list[dict]:
    """Attach the indexed doc when the title is in the library right now, else the TMDB record."""
    sem = asyncio.Semaphore(8)

    async def one(entry):
        kind = "tv" if entry.get("media_type") in ("tv", "series") else "movie"
        async with sem:
            try:
                doc = await _indexed_doc(kind, int(entry["tmdb_id"]))
            except Exception:
                doc = None
        item = {k: v for k, v in entry.items() if k not in ("lite", "tmdb_id")}
        item["doc"] = doc or dict(entry.get("lite") or {})
        return item

    return list(await asyncio.gather(*(one(e) for e in entries)))


async def get_week_releases(upcoming: bool = False) -> list[dict]:
    """Stored OTT list (instant). Same shape as before: [{doc, date, media_type, ...}]."""
    kind = _KINDS[bool(upcoming)]
    hit = _HYDRATED.get(kind)
    if hit and time.monotonic() - hit[0] < _HYDRATED_TTL:
        return hit[1]
    stored = None
    try:
        coll = await _cache_collection()
        stored = await coll.find_one({"_id": kind})
    except Exception as exc:
        LOGGER.warning(f"[OTT Radar] Could not read stored {kind} list: {exc}")
    if not stored or not stored.get("entries"):
        # First run (or empty DB): fill it once, then read it back.
        await refresh_ott_cache(upcoming=bool(upcoming))
        try:
            stored = await (await _cache_collection()).find_one({"_id": kind})
        except Exception:
            stored = None
    entries = (stored or {}).get("entries") or []
    lo, hi = _window(bool(upcoming))
    entries = [e for e in entries if lo <= str(e.get("date") or "") <= hi]
    items = await _hydrate_entries(entries)
    items.sort(key=lambda r: (r["date"], (r["doc"].get("title") or "").lower()))
    if items:
        _HYDRATED[kind] = (time.monotonic(), items)
    return items


async def ott_refresh_loop():
    """Refresh on every start-up (no matter how recent the last sync was), then hourly."""
    await asyncio.sleep(20)
    first = True
    while True:
        wait = OTT_REFRESH_SECONDS
        try:
            if first:
                first = False
                await refresh_ott_cache()
            else:
                coll = await _cache_collection()
                rows = [await coll.find_one({"_id": k}, {"updated_at": 1}) for k in _KINDS.values()]
                ages = [(datetime.utcnow() - r["updated_at"]).total_seconds() for r in rows if r and r.get("updated_at")]
                if len(ages) < 2 or max(ages) >= OTT_REFRESH_SECONDS - 120:
                    await refresh_ott_cache()
                else:
                    wait = max(60, OTT_REFRESH_SECONDS - max(ages))
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("[OTT Radar] Refresh loop error")
        await asyncio.sleep(wait)


def start_ott_refresher():
    global _refresh_task
    if _refresh_task is None or _refresh_task.done():
        _refresh_task = asyncio.create_task(ott_refresh_loop())
    return _refresh_task


async def search_titles(query: str) -> list[dict]:
    query = (query or "").strip()
    if not query:
        return []
    movies, shows = await asyncio.gather(
        tmdb("/search/movie", query=query, include_adult=False, page=1),
        tmdb("/search/tv", query=query, include_adult=False, page=1),
    )
    found = []
    for kind, payload in (("movie", movies), ("tv", shows)):
        for item in payload.get("results", []) or []:
            title = item.get("title") if kind == "movie" else item.get("name")
            if not title:
                continue
            found.append({
                "media_type": kind,
                "tmdb_id": int(item["id"]),
                "title": title,
                "date": item.get("release_date") if kind == "movie" else item.get("first_air_date"),
                "popularity": item.get("popularity") or 0,
            })
    def score(item):
        a = re.sub(r"[^a-z0-9]+", "", query.lower())
        b = re.sub(r"[^a-z0-9]+", "", item["title"].lower())
        return difflib.SequenceMatcher(None, a, b).ratio()
    found.sort(key=lambda item: (score(item), item["popularity"]), reverse=True)
    return found[:8]


def _card_info(doc: dict) -> dict:
    kind = "tv" if doc.get("media_type") in ("tv", "series") else "movie"
    seasons = []
    if kind == "tv":
        for season in doc.get("seasons") or []:
            if any(ep.get("telegram") for ep in season.get("episodes") or []):
                try:
                    seasons.append(int(season.get("season_number")))
                except (TypeError, ValueError):
                    continue
    return {
        "media_type": kind,
        "tmdb_id": doc.get("tmdb_id"),
        "imdb_id": doc.get("imdb_id"),
        "title": doc.get("title") or doc.get("name") or "Unknown",
        "year": doc.get("release_year"),
        "poster": doc.get("poster") or doc.get("cover") or "",
        "backdrop": doc.get("backdrop") or "",
        "description": doc.get("description") or doc.get("overview") or "",
        "rate": doc.get("rating") or doc.get("vote_average") or 0,
        "genres": doc.get("genres") or [],
        "season_numbers": seasons,
    }


async def send_title_card(client, chat_id: int, doc: dict, prefix: str = ""):
    from pyrogram.enums import ParseMode
    from Backend.helper.announcer import (
        _build_caption, _build_markup, announcement_image_url, announcement_photo,
    )
    info = _card_info(doc)
    caption = prefix + _build_caption(info)
    # Private bot poster cards are informational; addon installation belongs
    # in the subscriber setup menu, not on every title DM.
    markup = _build_markup(info, include_addon=False)
    sent = None
    try:
        if info.get("poster") or info.get("backdrop"):
            image_url = await announcement_image_url(info, audience="announcement")
            if image_url:
                photo = await announcement_photo(image_url)
                try:
                    sent = await client.send_photo(
                        chat_id, photo, caption=caption,
                        parse_mode=ParseMode.HTML, reply_markup=markup,
                    )
                finally:
                    photo.close()
    except Exception as exc:
        LOGGER.warning(f"[OTT Radar] Poster unavailable for {info.get('title')}: {exc}")
    if sent is None:
        sent = await client.send_message(
            chat_id, caption, parse_mode=ParseMode.HTML,
            reply_markup=markup, disable_web_page_preview=True,
        )
    return sent


async def _watch_collection():
    return db.dbs["tracking"]["ott_watchlist"]


async def add_watch(user_id: int, media_type: str, tmdb_id: int) -> str:
    status = await title_status(media_type, tmdb_id)
    if not status:
        return "Could not load this title from TMDB. Please try again."
    title = status.get("title") or "Unknown"
    if status["state"] in ("streaming", "released"):
        providers = ", ".join(status.get("providers") or [])
        suffix = f" on {providers}" if providers else ""
        return f"✅ <b>{_escape(title)}</b> is already released on OTT{_escape(suffix)}."
    collection = await _watch_collection()
    key = f"{user_id}:{status['media_type']}:{int(tmdb_id)}"
    existing = await collection.find_one({"_id": key})
    if existing:
        return f"🔔 Already watching <b>{_escape(title)}</b> for OTT updates."
    await collection.update_one(
        {"_id": key},
        {"$setOnInsert": {
            "user_id": int(user_id),
            "media_type": status["media_type"],
            "tmdb_id": int(tmdb_id),
            "title": title,
            "announced_date": status.get("date"),
            "created_at": datetime.utcnow(),
        }},
        upsert=True,
    )
    date_text = _short_date(status["date"]) if status.get("date") else "date not announced yet"
    return f"🔔 Watching <b>{_escape(title)}</b> — {date_text}. I'll message you when the OTT date is announced or it releases."


async def list_watchlist(user_id: int):
    collection = await _watch_collection()
    items = await collection.find({"user_id": int(user_id)}).sort("created_at", -1).to_list(length=50)
    return items


async def remove_watch(user_id: int, media_type: str, tmdb_id: int):
    collection = await _watch_collection()
    await collection.delete_one({
        "_id": f"{user_id}:{media_type}:{int(tmdb_id)}",
        "user_id": int(user_id),
    })


async def check_watchlist_once(client):
    collection = await _watch_collection()
    async for item in collection.find({}):
        try:
            status = await title_status(item.get("media_type"), int(item.get("tmdb_id")))
            if not status:
                continue
            today = today_ist().isoformat()
            release = status.get("date")
            reason = None
            finished = False
            if status["state"] == "streaming":
                reason = "✅ <b>Now streaming in India</b>" + (
                    "\n📺 " + " • ".join(_escape(x) for x in status.get("providers", []))
                    if status.get("providers") else ""
                )
                finished = True
            elif release and release <= today:
                reason = f"✅ <b>Released on OTT</b> ({_escape(_short_date(release))})"
                finished = True
            elif release and release != item.get("announced_date"):
                reason = (
                    "📅 <b>OTT date changed</b>\n" if item.get("announced_date")
                    else "📅 <b>OTT date announced</b>\n"
                ) + f"🗓 {_escape(_short_date(release))}"
            if not reason:
                continue
            located = await _indexed_doc(status["media_type"], int(item["tmdb_id"]))
            if located:
                await send_title_card(
                    client, int(item["user_id"]), located,
                    prefix=f"🔔 <b>OTT Radar Alert</b>\n{reason}\n\n",
                )
            else:
                await client.send_message(
                    int(item["user_id"]),
                    f"🔔 <b>OTT Radar Alert</b>\n{reason}\n\n🎬 <b>{_escape(status['title'])}</b>",
                    parse_mode="html",
                )
            if finished:
                await collection.delete_one({"_id": item["_id"]})
            else:
                await collection.update_one(
                    {"_id": item["_id"]},
                    {"$set": {"announced_date": release, "updated_at": datetime.utcnow()}},
                )
            await asyncio.sleep(0.5)
        except Exception as exc:
            # Failed DM delivery is retried on the next scheduler pass.
            LOGGER.warning(f"[OTT Radar] Watchlist check failed for {item.get('_id')}: {exc}")


async def watchlist_loop(client):
    await asyncio.sleep(90)
    while True:
        try:
            await check_watchlist_once(client)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("[OTT Radar] Watchlist scheduler error")
        await asyncio.sleep(6 * 60 * 60)


def start_watchlist_scheduler(client):
    global _watch_task
    if _watch_task is None or _watch_task.done():
        _watch_task = asyncio.create_task(watchlist_loop(client))
    return _watch_task
