"""Minimal Trakt API client (read-only, public endpoints).

Only needs a Trakt app *Client ID* (Settings -> Trakt API Key). Used to:

* sharpen OTT release dates (digital release dates per country, episode air times),
* show cast / director and community comments on the public library page.

Every function degrades to an empty result when the key is missing or Trakt is
unreachable; callers never need to guard against exceptions.
"""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import httpx

from Backend.logger import LOGGER

TRAKT_BASE = "https://api.trakt.tv"
IST = ZoneInfo("Asia/Kolkata")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_CACHE: Dict[tuple, tuple[float, Any]] = {}
_CACHE_TTL = 6 * 3600          # release data barely moves within a few hours
_CACHE_MAX = 3000
_SEM = asyncio.Semaphore(4)    # Trakt allows ~1000 GETs / 5 min: stay polite
_blocked_until = 0.0           # global back-off after a 429


def trakt_api_key() -> str:
    try:
        from Backend.helper.settings_manager import SettingsManager
        key = SettingsManager.current().trakt_api
        if key:
            return key
    except Exception:
        pass
    try:
        from Backend.config import Telegram
        return getattr(Telegram, "TRAKT_API", "") or ""
    except Exception:
        return ""


def enabled() -> bool:
    return bool(trakt_api_key())


def _cache_get(key):
    hit = _CACHE.get(key)
    if hit and time.monotonic() - hit[0] < _CACHE_TTL:
        return True, hit[1]
    if hit:
        _CACHE.pop(key, None)
    return False, None


def _cache_put(key, value):
    if len(_CACHE) >= _CACHE_MAX:
        for k in list(_CACHE)[: _CACHE_MAX // 5]:
            _CACHE.pop(k, None)
    _CACHE[key] = (time.monotonic(), value)


async def trakt(path: str, **params) -> Any:
    """GET a Trakt endpoint. Returns parsed JSON, or None on any failure / empty reply."""
    global _blocked_until
    api_key = trakt_api_key()
    if not api_key:
        return None
    key = (path, tuple(sorted(params.items())))
    found, value = _cache_get(key)
    if found:
        return value
    if time.monotonic() < _blocked_until:
        return None
    headers = {
        "Content-Type": "application/json",
        "trakt-api-version": "2",
        "trakt-api-key": api_key,
        "User-Agent": "Caitlin-Stream/1.0",
    }
    async with _SEM:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=6.0)) as client:
                resp = await client.get(f"{TRAKT_BASE}{path}", params=params, headers=headers)
        except Exception as exc:
            LOGGER.warning(f"[Trakt] {path} failed: {exc}")
            return None
    if resp.status_code == 429:
        wait = 30
        try:
            wait = min(120, int(resp.headers.get("Retry-After") or 30))
        except ValueError:
            pass
        _blocked_until = time.monotonic() + wait
        LOGGER.warning(f"[Trakt] rate limited; pausing Trakt lookups for {wait}s")
        return None
    if resp.status_code == 204:
        _cache_put(key, None)
        return None
    if resp.status_code in (401, 403):
        LOGGER.warning("[Trakt] API key rejected (check the Client ID in Settings)")
        return None
    if resp.status_code != 200:
        if resp.status_code != 404:
            LOGGER.debug(f"[Trakt] {path} returned {resp.status_code}")
        _cache_put(key, None)
        return None
    try:
        data = resp.json()
    except Exception:
        return None
    _cache_put(key, data)
    return data


def _kind(media_type: str) -> str:
    return "shows" if media_type in ("tv", "series", "show", "shows") else "movies"


async def resolve(media_type: str, tmdb_id: Any = None, imdb_id: str = "") -> Optional[str]:
    """Identifier Trakt accepts in URLs: the IMDb id when known, else the Trakt id via TMDB search."""
    imdb = (imdb_id or "").strip().lower()
    if re.fullmatch(r"tt\d{5,}", imdb):
        return imdb
    try:
        tid = int(tmdb_id)
    except (TypeError, ValueError):
        return None
    kind = "show" if _kind(media_type) == "shows" else "movie"
    rows = await trakt(f"/search/tmdb/{tid}", type=kind)
    for row in rows or []:
        obj = row.get(kind) or {}
        ids = obj.get("ids") or {}
        if ids.get("tmdb") == tid and ids.get("trakt"):
            return str(ids["trakt"])
    return None


# ---------------------------------------------------------------------------
# Release dates
# ---------------------------------------------------------------------------
async def movie_digital_dates(ref: Optional[str]) -> Dict[str, List[str]]:
    """{country_code: [YYYY-MM-DD, ...]} of Trakt 'digital' releases (streaming / VOD)."""
    if not ref:
        return {}
    rows = await trakt(f"/movies/{ref}/releases")
    out: Dict[str, List[str]] = {}
    for row in rows or []:
        if str(row.get("release_type") or "").lower() != "digital":
            continue
        value = str(row.get("release_date") or "")[:10]
        code = str(row.get("country") or "").upper()
        if _DATE_RE.match(value) and code:
            out.setdefault(code, []).append(value)
    return out


def _ist_date(stamp: Any) -> str:
    """Trakt first_aired is a UTC timestamp; the OTT tracker is India-centric, so use the IST date."""
    text = str(stamp or "")
    if not text:
        return ""
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(IST).date().isoformat()
    except ValueError:
        return text[:10] if _DATE_RE.match(text[:10]) else ""


def _episode(row: Optional[dict]) -> Optional[dict]:
    if not row:
        return None
    date = _ist_date(row.get("first_aired"))
    if not date:
        return None
    return {
        "date": date,
        "season": row.get("season"),
        "episode": row.get("number"),
        "title": row.get("title") or "",
    }


async def show_episodes(ref: Optional[str]) -> Dict[str, Optional[dict]]:
    """{'next': {...}|None, 'last': {...}|None} with IST air dates."""
    if not ref:
        return {"next": None, "last": None}
    nxt, last = await asyncio.gather(
        trakt(f"/shows/{ref}/next_episode"),
        trakt(f"/shows/{ref}/last_episode"),
    )
    return {"next": _episode(nxt), "last": _episode(last)}


# ---------------------------------------------------------------------------
# Cast / crew / comments
# ---------------------------------------------------------------------------
def _first(row: dict, plural: str, singular: str) -> List[str]:
    values = row.get(plural)
    if not values and row.get(singular):
        values = [row[singular]]
    return [str(v) for v in values or [] if v]


async def people(media_type: str, ref: Optional[str], cast_limit: int = 18) -> dict:
    if not ref:
        return {}
    data = await trakt(f"/{_kind(media_type)}/{ref}/people")
    if not isinstance(data, dict):
        return {}
    cast = []
    for row in (data.get("cast") or [])[:cast_limit]:
        person = row.get("person") or {}
        if not person.get("name"):
            continue
        cast.append({
            "name": person["name"],
            "role": ", ".join(_first(row, "characters", "character")[:2]),
            "tmdb_person_id": (person.get("ids") or {}).get("tmdb"),
        })
    crew = data.get("crew") or {}

    def pick(group: str, words: tuple) -> List[dict]:
        found, seen = [], set()
        for row in crew.get(group) or []:
            person = row.get("person") or {}
            name = person.get("name")
            jobs = _first(row, "jobs", "job")
            if not name or name in seen:
                continue
            if words and jobs and not any(w in j.lower() for j in jobs for w in words):
                continue
            seen.add(name)
            found.append({"name": name, "role": ", ".join(jobs[:2]),
                          "tmdb_person_id": (person.get("ids") or {}).get("tmdb")})
        return found

    return {
        "cast": cast,
        "directors": pick("directing", ("director",))[:4],
        "writers": pick("writing", ("writer", "screenplay", "story", "creator"))[:4],
    }


async def comments(media_type: str, ref: Optional[str], limit: int = 3) -> List[dict]:
    if not ref:
        return []
    rows = await trakt(f"/{_kind(media_type)}/{ref}/comments/likes", limit=limit * 2)
    out = []
    for row in rows or []:
        text = str(row.get("comment") or "").strip()
        if len(text) < 20:
            continue
        user = row.get("user") or {}
        out.append({
            "author": user.get("name") or user.get("username") or "Trakt user",
            "text": text[:1200],
            "rating": row.get("user_rating"),
            "likes": row.get("likes") or 0,
            "spoiler": bool(row.get("spoiler")),
            "review": bool(row.get("review")),
            "date": str(row.get("created_at") or "")[:10],
            "source": "Trakt",
        })
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# Ratings and the public Trakt page
# ---------------------------------------------------------------------------
async def trailer(media_type: str, ref: Optional[str]) -> str:
    """Direct trailer URL from Trakt's extended title info, or ''."""
    if not ref:
        return ""
    data = await trakt(f"/{_kind(media_type)}/{ref}", extended="full")
    if not isinstance(data, dict):
        return ""
    return str(data.get("trailer") or "").strip()


async def rating(media_type: str, ref: Optional[str]) -> Optional[dict]:
    """{'rating': 0-10, 'votes': n} from Trakt's community ratings."""
    if not ref:
        return None
    data = await trakt(f"/{_kind(media_type)}/{ref}/ratings")
    if not isinstance(data, dict) or not data.get("rating"):
        return None
    return {"rating": float(data["rating"]), "votes": int(data.get("votes") or 0)}


async def title_url(media_type: str, tmdb_id: Any = None, imdb_id: str = "") -> str:
    """Public trakt.tv page of a title. Uses the real slug when the API key is set, else a redirecting search link."""
    kind = "show" if _kind(media_type) == "shows" else "movie"
    path = "shows" if kind == "show" else "movies"
    imdb = (imdb_id or "").strip().lower()
    if enabled():
        try:
            rows = None
            if re.fullmatch(r"tt\d{5,}", imdb):
                rows = await trakt(f"/search/imdb/{imdb}", type=kind)
            elif tmdb_id:
                rows = await trakt(f"/search/tmdb/{int(tmdb_id)}", type=kind)
            for row in rows or []:
                slug = ((row.get(kind) or {}).get("ids") or {}).get("slug")
                if slug:
                    return f"https://trakt.tv/{path}/{slug}"
        except Exception:
            pass
    # trakt.tv redirects these search URLs straight to the title page.
    if re.fullmatch(r"tt\d{5,}", imdb):
        return f"https://trakt.tv/search/imdb/{imdb}"
    if tmdb_id:
        return f"https://trakt.tv/search/tmdb/{int(tmdb_id)}?id_type={kind}"
    return ""
