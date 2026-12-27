"""Release-state helpers for the public /library page.

* Series  -> ongoing flag + next episode air date (TMDB ``next_episode_to_air``)
* Movies  -> upcoming OTT date, flagged when it lands within ``OTT_WINDOW_DAYS``
* Both    -> "coming soon": announced, but no exact release info yet
* Both    -> IMDb id (so titles outside the library can still open in Nuvio)

Reuses the cached TMDB fetcher and the release rule from ``ott_radar`` (released
on OTT in ANY country counts as released; the date is the earliest worldwide,
Trakt-refined when a Trakt key is set), so the library and the OTT radar agree.
"""

from __future__ import annotations

import asyncio
import re
from datetime import date
from typing import Any, Dict, List, Optional

from Backend.helper.ott_radar import _earliest_digital, _refine_episodes, today_ist, tmdb
from Backend.logger import LOGGER

OTT_WINDOW_DAYS = 30
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ONGOING = {"returning series", "in production", "planned", "pilot"}


def _kind(media_type: str) -> str:
    return "tv" if media_type in ("tv", "series") else "movie"


def _days_until(value: str) -> Optional[int]:
    if not value or not _DATE_RE.match(value):
        return None
    try:
        return (date.fromisoformat(value) - today_ist()).days
    except ValueError:
        return None


THEATER_WINDOW_DAYS = 75      # a theatrical release counts as "in theaters" for this long


def _dates_by_region(detail: dict, types: tuple) -> Dict[str, List[str]]:
    by_region: Dict[str, List[str]] = {}
    for country in (detail.get("release_dates") or {}).get("results", []) or []:
        code = country.get("iso_3166_1") or ""
        for item in country.get("release_dates", []) or []:
            value = str(item.get("release_date") or "")[:10]
            if item.get("type") in types and _DATE_RE.match(value):
                by_region.setdefault(code, []).append(value)
    return by_region


def _india_first(by_region: Dict[str, List[str]]) -> List[str]:
    return sorted(by_region.get("IN") or [d for v in by_region.values() for d in v])


def _movie_release_state(detail: dict, ott_released: bool) -> Dict[str, Any]:
    """Where a movie is in its run (in theaters / released on OTT). Not shown as poster tags."""
    today = today_ist().isoformat()
    theatrical = _india_first(_dates_by_region(detail, (2, 3)))
    past = [d for d in theatrical if d <= today]
    future = [d for d in theatrical if d > today]
    out: Dict[str, Any] = {"ott_released": ott_released, "in_theaters": False}
    if past and not ott_released:
        age = (today_ist() - date.fromisoformat(past[-1])).days
        out["in_theaters"] = age <= THEATER_WINDOW_DAYS
    elif future and not past:
        days = _days_until(future[0])
        if days is not None and 0 < days <= OTT_WINDOW_DAYS:
            out["cinema_release"] = {"date": future[0], "days": days}
    return out


_UNRELEASED_MOVIE = {"rumored", "planned", "in production", "post production"}
_UNRELEASED_TV = {"planned", "in production", "pilot"}


def _movie_coming_soon(detail: dict) -> bool:
    """Announced, but no exact release date of any kind."""
    if str(detail.get("status") or "").lower() not in _UNRELEASED_MOVIE:
        return False
    if _DATE_RE.match(str(detail.get("release_date") or "")[:10]):
        return False
    return not any(
        _DATE_RE.match(str(r.get("release_date") or "")[:10])
        for c in (detail.get("release_dates") or {}).get("results", []) or []
        for r in c.get("release_dates", []) or []
    )


async def get_status(media_type: str, tmdb_id: Any) -> Dict[str, Any]:
    """Never raises; returns {} when TMDB is unavailable."""
    try:
        tid = int(tmdb_id)
    except (TypeError, ValueError):
        return {}
    kind = _kind(media_type)
    try:
        detail = await tmdb(
            f"/{kind}/{tid}",
            append_to_response="external_ids" if kind == "tv" else "external_ids,release_dates",
        )
    except Exception as exc:
        LOGGER.debug("[Library status] %s/%s failed: %s", kind, tid, exc)
        return {}
    if not detail:
        return {}

    imdb = ((detail.get("external_ids") or {}).get("imdb_id") or detail.get("imdb_id") or "")
    out: Dict[str, Any] = {
        "imdb_id": imdb,
        "overview": detail.get("overview") or "",
        "backdrop_path": detail.get("backdrop_path") or "",
    }
    if kind == "tv":
        nxt, last = await _refine_episodes(detail, imdb, tid)
        status = str(detail.get("status") or "").lower()
        first_air = str(detail.get("first_air_date") or "")[:10]
        # Not a single episode out yet.
        started = bool(last) or (_DATE_RE.match(first_air) and first_air <= today_ist().isoformat())
        nxt_days = _days_until(nxt["date"]) if nxt and nxt.get("date") else None
        out["ongoing"] = bool(started and nxt_days is not None and 0 <= nxt_days <= 7)
        premiere = str((nxt or {}).get("date") or first_air)
        if _DATE_RE.match(premiere):
            out["ott_release_date"] = premiere
        pdays = _days_until(premiere) if not last else None
        if pdays is not None and 0 <= pdays <= OTT_WINDOW_DAYS:
            # Not premiered yet: upcoming (not ongoing), requests stay closed.
            out["ongoing"] = False
            out["ott_release"] = {"date": premiere, "days": pdays, "region": ""}
        elif nxt:
            out["next_episode"] = {
                "air_date": nxt["date"],
                "days": _days_until(nxt["date"]),
                "season": nxt.get("season"),
                "episode": nxt.get("episode"),
                "title": nxt.get("title") or "",
            }
        out["coming_soon"] = bool(
            status in _UNRELEASED_TV and not last and not nxt and not _DATE_RE.match(first_air)
        )
    else:
        ott, region = await _earliest_digital(detail.get("release_dates") or {}, imdb, tid)
        if ott:
            out["ott_release_date"] = ott
            out["ott_release_region"] = region
        today = today_ist().isoformat()
        released = bool(ott and ott <= today)
        out.update(_movie_release_state(detail, released))
        days = _days_until(ott) if ott else None
        if ott and days is not None and 0 <= days <= OTT_WINDOW_DAYS and not released:
            out["ott_release"] = {"date": ott, "days": days, "region": region}
        out["coming_soon"] = _movie_coming_soon(detail)
    return out


async def get_ongoing_map(tmdb_ids: List[int]) -> Dict[str, bool]:
    """{tmdb_id: ongoing} for a page of series cards (cached by ott_radar)."""
    ids = list(dict.fromkeys(int(i) for i in tmdb_ids))[:60]
    sem = asyncio.Semaphore(8)

    async def one(i: int):
        async with sem:
            s = await get_status("tv", i)
        return str(i), bool(s.get("ongoing"))

    return dict(await asyncio.gather(*(one(i) for i in ids)))


async def get_upcoming_map(tmdb_ids: List[int]) -> Dict[str, int]:
    """{tmdb_id: days} for movies whose OTT release lands within the window."""
    ids = list(dict.fromkeys(int(i) for i in tmdb_ids))[:60]
    sem = asyncio.Semaphore(8)

    async def one(i: int):
        async with sem:
            s = await get_status("movie", i)
        ott = s.get("ott_release")
        return str(i), (ott["days"] if ott else None)

    return {k: v for k, v in await asyncio.gather(*(one(i) for i in ids)) if v is not None}


async def get_upcoming_series_map(tmdb_ids: List[int]) -> Dict[str, int]:
    """{tmdb_id: days} for series that premiere within the window (never ongoing ones)."""
    ids = list(dict.fromkeys(int(i) for i in tmdb_ids))[:60]
    sem = asyncio.Semaphore(8)

    async def one(i: int):
        async with sem:
            s = await get_status("tv", i)
        ott = s.get("ott_release")
        return str(i), (ott["days"] if ott else None)

    return {k: v for k, v in await asyncio.gather(*(one(i) for i in ids)) if v is not None}


async def get_soon_map(media_type: str, tmdb_ids: List[int]) -> Dict[str, bool]:
    """{tmdb_id: True} for titles that are announced but have no exact release info yet."""
    ids = list(dict.fromkeys(int(i) for i in tmdb_ids))[:60]
    sem = asyncio.Semaphore(8)

    async def one(i: int):
        async with sem:
            s = await get_status(media_type, i)
        return str(i), bool(s.get("coming_soon"))

    return {k: True for k, v in await asyncio.gather(*(one(i) for i in ids)) if v}


async def get_movie_badges(tmdb_ids: List[int]) -> Dict[str, dict]:
    """{tmdb_id: {ott, cinema, theaters, ott_released}} for a page of movie cards."""
    ids = list(dict.fromkeys(int(i) for i in tmdb_ids))[:60]
    sem = asyncio.Semaphore(8)

    async def one(i: int):
        async with sem:
            s = await get_status("movie", i)
        return str(i), {
            "ott": (s.get("ott_release") or {}).get("days"),
            "cinema": (s.get("cinema_release") or {}).get("days"),
            "soon": bool(s.get("coming_soon")),
            "theaters": bool(s.get("in_theaters")),
            "ott_released": bool(s.get("ott_released")),
        }

    return dict(await asyncio.gather(*(one(i) for i in ids)))
