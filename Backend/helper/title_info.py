"""Cast, director and community reviews for the public library drawer.

Trakt is preferred when a Trakt API key is set (Settings). TMDB fills in profile
photos and acts as the fallback for cast / director / reviews when Trakt is not
configured or has nothing for the title.
"""
from __future__ import annotations

import asyncio
import os
import re
import time
from typing import Any, Dict, List, Optional

import httpx

from Backend.helper import trakt as trakt_api
from Backend.helper.ott_radar import tmdb
from Backend.logger import LOGGER

_PHOTO = "https://image.tmdb.org/t/p/w185"
_TTL = 1800
_CACHE: Dict[tuple, tuple[float, dict]] = {}
_CACHE_MAX = 400
_MAX_REVIEWS = 10
_LOGO = "https://image.tmdb.org/t/p/w92"


def _kind(media_type: str) -> str:
    return "tv" if media_type in ("tv", "series") else "movie"


def _photo(path: Optional[str]) -> str:
    return f"{_PHOTO}{path}" if path else ""


def _trailer(videos: Optional[dict]) -> str:
    """Best YouTube trailer URL from TMDB's videos block ('' when there is none)."""
    rows = [v for v in (videos or {}).get("results", []) if v.get("site") == "YouTube" and v.get("key")]
    if not rows:
        return ""

    def rank(v: dict) -> tuple:
        return (v.get("type") == "Trailer", bool(v.get("official")), v.get("iso_639_1") == "en",
                str(v.get("published_at") or ""))

    best = max(rows, key=rank)
    return f"https://www.youtube.com/watch?v={best['key']}"


async def _omdb(imdb_id: str) -> dict:
    """Rotten Tomatoes / Metacritic / IMDb scores. Optional: needs OMDB_API in the config."""
    key = os.getenv("OMDB_API", "")
    if not key:
        try:
            from Backend.config import Telegram
            key = getattr(Telegram, "OMDB_API", "") or ""
        except Exception:
            key = ""
    if not key or not re.fullmatch(r"tt\d{5,}", (imdb_id or "").lower()):
        return {}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0)) as client:
            resp = await client.get("https://www.omdbapi.com/", params={"i": imdb_id, "apikey": key, "tomatoes": "true"})
        data = resp.json() if resp.status_code == 200 else {}
    except Exception as exc:
        LOGGER.debug("[TitleInfo] OMDb lookup failed: %s", exc)
        return {}
    return data if str(data.get("Response")) == "True" else {}


def _ratings(kind: str, tid: Optional[int], imdb: str, title: str, tmdb_rating: dict,
             trakt_rating: Optional[dict], omdb: dict, trakt_url: str) -> List[dict]:
    """Rating providers shown under the title, in display order. Missing scores are skipped."""
    out: List[dict] = []
    by_name = {str(r.get("Source")): str(r.get("Value") or "") for r in (omdb.get("Ratings") or [])}
    imdb_score = str(omdb.get("imdbRating") or "")
    if imdb_score and imdb_score != "N/A":
        out.append({"id": "imdb", "label": "IMDb", "value": imdb_score, "suffix": "/10",
                    "votes": str(omdb.get("imdbVotes") or "").replace("N/A", ""),
                    "url": f"https://www.imdb.com/title/{imdb}" if imdb else ""})
    rt = by_name.get("Rotten Tomatoes", "")
    if rt:
        out.append({"id": "rt", "label": "Rotten Tomatoes", "value": rt.rstrip("%"), "suffix": "%",
                    "url": f"https://www.rottentomatoes.com/search?search={title}" if title else ""})
    aud = str(omdb.get("tomatoUserMeter") or "")
    if aud.isdigit():
        out.append({"id": "rt_audience", "label": "Rotten Tomatoes audience", "value": aud, "suffix": "%", "url": ""})
    mc = by_name.get("Metacritic", "")
    if mc:
        out.append({"id": "metacritic", "label": "Metacritic", "value": mc.split("/")[0], "suffix": "",
                    "url": f"https://www.metacritic.com/search/{title}/" if title else ""})
    if tmdb_rating and tmdb_rating.get("rating"):
        out.append({"id": "tmdb", "label": "TMDB", "value": f"{tmdb_rating['rating'] * 10:.0f}", "suffix": "%",
                    "votes": str(tmdb_rating.get("votes") or ""),
                    "url": f"https://www.themoviedb.org/{kind}/{tid}" if tid else ""})
    if trakt_rating and trakt_rating.get("rating"):
        out.append({"id": "trakt", "label": "Trakt", "value": f"{trakt_rating['rating'] * 10:.0f}", "suffix": "%",
                    "votes": str(trakt_rating.get("votes") or ""), "url": trakt_url})
    return out


def _certification(detail: Optional[dict]) -> str:
    """Age rating: India first, then US, then any region with a value."""
    d = detail or {}
    found: dict = {}
    for r in (d.get("release_dates") or {}).get("results") or []:
        for rel in r.get("release_dates") or []:
            c = str(rel.get("certification") or "").strip()
            if c:
                found.setdefault(r.get("iso_3166_1"), c)
    for r in (d.get("content_ratings") or {}).get("results") or []:
        c = str(r.get("rating") or "").strip()
        if c:
            found.setdefault(r.get("iso_3166_1"), c)
    return next((found[c] for c in ("IN", "US") if c in found), next(iter(found.values()), ""))


def _watch(detail: Optional[dict]) -> dict:
    """Where the title streams / rents / sells. India first, then US, then any region with data."""
    results = ((detail or {}).get("watch/providers") or {}).get("results") or {}
    code = next((c for c in ("IN", "US") if (results.get(c) or {}).get(
        "flatrate") or (results.get(c) or {}).get("rent") or (results.get(c) or {}).get("buy")), "")
    if not code:
        code = next((c for c, r in results.items() if r and (r.get("flatrate") or r.get("rent") or r.get("buy"))), "")
    if not code:
        return {}
    region = results[code]

    def rows(key: str) -> List[dict]:
        seen, out = set(), []
        for p in region.get(key) or []:
            name = str(p.get("provider_name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            out.append({"name": name, "logo": f"{_LOGO}{p['logo_path']}" if p.get("logo_path") else ""})
        return out

    return {"region": code, "link": region.get("link") or "",
            "stream": rows("flatrate"), "free": rows("free") + rows("ads"),
            "rent": rows("rent"), "buy": rows("buy")}


async def _tmdb_side(kind: str, tmdb_id: int) -> dict:
    """TMDB credits (photos + fallback names) and reviews, in one pass."""
    detail, reviews = await asyncio.gather(
        tmdb(f"/{kind}/{tmdb_id}", append_to_response="credits,external_ids,videos,watch/providers,release_dates,content_ratings",
             include_video_language="en,null"),
        tmdb(f"/{kind}/{tmdb_id}/reviews"),
    )
    credits = (detail or {}).get("credits") or {}
    cast = [
        {"name": c.get("name"), "role": c.get("character") or "",
         "tmdb_person_id": c.get("id"), "photo": _photo(c.get("profile_path"))}
        for c in (credits.get("cast") or [])[:18] if c.get("name")
    ]
    crew = credits.get("crew") or []
    directors = [
        {"name": c["name"], "role": "Director", "tmdb_person_id": c.get("id"),
         "photo": _photo(c.get("profile_path"))}
        for c in crew if c.get("job") == "Director" and c.get("name")
    ]
    writers = [
        {"name": c["name"], "role": c.get("job") or "Writer", "tmdb_person_id": c.get("id"),
         "photo": _photo(c.get("profile_path"))}
        for c in crew if c.get("job") in ("Writer", "Screenplay", "Story") and c.get("name")
    ]
    if kind == "tv":
        directors = directors or [
            {"name": c["name"], "role": "Creator", "tmdb_person_id": c.get("id"),
             "photo": _photo(c.get("profile_path"))}
            for c in (detail or {}).get("created_by") or [] if c.get("name")
        ]
    out_reviews = []
    for r in (reviews or {}).get("results", [])[:_MAX_REVIEWS * 2]:
        text = str(r.get("content") or "").strip()
        if len(text) < 20:
            continue
        details = r.get("author_details") or {}
        out_reviews.append({
            "author": r.get("author") or details.get("username") or "TMDB user",
            "text": text[:1200], "rating": details.get("rating"), "likes": 0,
            "spoiler": False, "review": True,
            "date": str(r.get("created_at") or "")[:10], "source": "TMDB",
        })
    out_reviews.sort(key=lambda r: (float(r.get("rating") or 0), len(r.get("text") or "")), reverse=True)
    trailer_url = _trailer((detail or {}).get("videos"))
    if not trailer_url and tmdb_id:
        all_videos = await tmdb(f"/{kind}/{tmdb_id}/videos")
        trailer_url = _trailer(all_videos)
    return {"cast": cast, "directors": directors[:4], "watch": _watch(detail), "writers": writers[:4], "reviews": out_reviews[:_MAX_REVIEWS],
            "trailer": trailer_url, "certification": _certification(detail),
            "tmdb_rating": {"rating": float((detail or {}).get("vote_average") or 0),
                            "votes": int((detail or {}).get("vote_count") or 0)},
            "imdb_id": (detail or {}).get("imdb_id") or ((detail or {}).get("external_ids") or {}).get("imdb_id") or ""}


async def get_title_info(media_type: str, tmdb_id: Any = None, imdb_id: str = "") -> dict:
    kind = _kind(media_type)
    try:
        tid = int(tmdb_id) if tmdb_id else None
    except (TypeError, ValueError):
        tid = None
    if not tid and not imdb_id:
        return {}
    ck = (kind, tid, (imdb_id or "").lower())
    hit = _CACHE.get(ck)
    if hit and time.monotonic() - hit[0] < _TTL:
        return hit[1]

    side = await _tmdb_side(kind, tid) if tid else {}
    imdb = (imdb_id or side.get("imdb_id") or "").lower()
    ref = None
    people: dict = {}
    comments: List[dict] = []
    trakt_rating: Optional[dict] = None
    if trakt_api.enabled():
        ref = await trakt_api.resolve(kind, tid, imdb)
        people, comments, trakt_rating = await asyncio.gather(
            trakt_api.people(kind, ref), trakt_api.comments(kind, ref, _MAX_REVIEWS),
            trakt_api.rating(kind, ref),
        )
    trakt_url, omdb = await asyncio.gather(trakt_api.title_url(kind, tid, imdb), _omdb(imdb))

    photos = {c["tmdb_person_id"]: c["photo"]
              for group in ("cast", "directors", "writers") for c in side.get(group, [])
              if c.get("tmdb_person_id") and c.get("photo")}

    def merged(group: str) -> List[dict]:
        rows = (people or {}).get(group) or side.get(group) or []
        return [{"name": r["name"], "role": r.get("role") or "",
                 "photo": r.get("photo") or photos.get(r.get("tmdb_person_id"), "")} for r in rows]

    # Resolve direct trailer URL from available APIs (TMDB -> Trakt -> Cinemeta).
    trailer_url = side.get("trailer") or ""
    if not trailer_url and ref and trakt_api.enabled():
        try:
            trailer_url = await trakt_api.trailer(kind, ref)
        except Exception:
            trailer_url = ""
    if not trailer_url and re.fullmatch(r"tt\d{5,}", imdb):
        try:
            from Backend.helper.metadata.providers.cinemeta import BASE_URL as _CM_BASE, _fetch_json as _cm_json
            cm_type = "series" if kind == "tv" else "movie"
            cm_data = await _cm_json(f"{_CM_BASE}/meta/{cm_type}/{imdb}.json")
            meta = (cm_data or {}).get("meta") or {}
            trailers = meta.get("trailers") or []
            yt_key = next((t.get("source") for t in trailers if isinstance(t, dict) and t.get("source")), "")
            if not yt_key:
                tstreams = meta.get("trailerStreams") or []
                yt_key = next((t.get("ytId") for t in tstreams if isinstance(t, dict) and t.get("ytId")), "")
            if yt_key:
                trailer_url = f"https://www.youtube.com/watch?v={yt_key}"
        except Exception:
            trailer_url = ""

    # Popular first: most-liked Trakt comments, else the best-rated TMDB reviews.
    reviews = sorted(comments or side.get("reviews") or [],
                     key=lambda r: (int(r.get("likes") or 0), float(r.get("rating") or 0)),
                     reverse=True)[:_MAX_REVIEWS]
    out = {
        "cast": merged("cast"),
        "directors": merged("directors"),
        "writers": merged("writers"),
        "reviews": reviews,
        "review_source": (reviews[0]["source"] if reviews else ""),
        "source": "trakt" if (people or comments) else ("tmdb" if side else ""),
        "trailer": trailer_url,
        "certification": side.get("certification") or str(omdb.get("Rated") or "").replace("N/A", "").strip(),
        "watch": side.get("watch") or {},
        "trakt_url": trakt_url,
        "ratings": _ratings(kind, tid, imdb, str(omdb.get("Title") or ""), side.get("tmdb_rating") or {},
                            trakt_rating, omdb, trakt_url),
    }
    if len(_CACHE) >= _CACHE_MAX:
        for k in list(_CACHE)[: _CACHE_MAX // 5]:
            _CACHE.pop(k, None)
    if out["cast"] or out["directors"] or out["reviews"] or out["watch"]:
        _CACHE[ck] = (time.monotonic(), out)
    return out
