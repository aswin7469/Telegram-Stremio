"""Private quality-data bridge for PostersPlus.

The bridge exposes only title IDs and the quality labels already indexed by
Caitlin Stream. It never exposes Telegram message IDs, channel IDs, file links,
or database credentials.
"""
from __future__ import annotations

import hmac
import re
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Header, HTTPException

from Backend import db
from Backend.config import Telegram
from Backend.logger import LOGGER

router = APIRouter(prefix="/api/integrations/posterplus", tags=["PostersPlus integration"])

_QUALITY_ORDER = ("SD", "480p", "720p", "1080p", "4K")


def _quality(value: Any) -> str | None:
    text = str(value or "").strip().upper().replace(" ", "")
    if not text:
        return None
    if any(x in text for x in ("2160", "4K", "UHD")):
        return "4K"
    if any(x in text for x in ("1080", "FHD")):
        return "1080p"
    if any(x in text for x in ("720", "HD")):
        return "720p"
    if any(x in text for x in ("480", "SD", "DVD")):
        return "480p"
    return None


def _rank(value: str | None) -> int:
    try:
        return _QUALITY_ORDER.index(value or "")
    except ValueError:
        return -1


def _file_quality(item: dict) -> str | None:
    """Prefer parsed filename resolution over generic stored labels such as HD."""
    name = str(item.get("name") or "")
    if name:
        try:
            from Backend.helper.stream_formatter import parse_filename
            parsed = parse_filename(name)
            parsed_quality = _quality(parsed.get("resolution"))
            if parsed_quality:
                return parsed_quality
        except Exception:
            pass
    return _quality(item.get("quality"))


def _quality_summary(rows: list[dict]) -> dict:
    qualities = sorted(
        {q for row in rows for q in row.get("qualities", [])},
        key=_rank,
        reverse=True,
    )
    return {"quality": qualities[0] if qualities else None, "qualities": qualities}


def _file_tags(items: list[dict]) -> dict:
    """Extract normalized visual/audio labels from indexed Telegram filenames."""
    from Backend.helper.stream_formatter import parse_filename

    visual: set[str] = set()
    audio: set[str] = set()
    for item in items:
        name = str(item.get("name") or "")
        if not name:
            continue
        try:
            parsed = parse_filename(name)
        except Exception:
            continue
        if re.search(r"(?i)imax[ ._-]?enhanced", name):
            visual.add("IMAX Enhanced")
        for tag in parsed.get("visualTags") or []:
            normalized = str(tag).strip().upper()
            label = {
                "DV": "Dolby Vision", "IMAX": "IMAX", "HDR10+": "HDR10+",
                "HDR10": "HDR10", "HDR": "HDR", "HLG": "HLG", "SDR": "SDR",
            }.get(normalized)
            if label:
                visual.add(label)
        if "IMAX" in {str(x).upper() for x in (parsed.get("editions") or [])}:
            visual.add("IMAX")
        for tag in parsed.get("audioTags") or []:
            normalized = str(tag).strip().upper()
            label = {
                "ATMOS": "Dolby Atmos", "DD+": "Dolby", "DD": "Dolby",
                "DTS:X": "DTS:X", "DTS-HD MA": "DTS-HD MA",
                "DTS-HD": "DTS-HD", "DTS-ES": "DTS-ES", "DTS": "DTS",
                "TRUEHD": "TrueHD",
            }.get(normalized)
            if label:
                audio.add(label)
    if "Dolby Atmos" in audio:
        audio.discard("Dolby")
    visual_order = ["IMAX Enhanced", "IMAX", "Dolby Vision", "HDR10+", "HDR10", "HDR", "HLG", "SDR"]
    audio_order = ["Dolby Atmos", "DTS:X", "TrueHD", "DTS-HD MA", "DTS-HD", "DTS-ES", "DTS", "Dolby"]
    return {
        "visual": [x for x in visual_order if x in visual],
        "audio": [x for x in audio_order if x in audio],
    }


def _episode_quality(episode: dict, season_number: int) -> dict:
    telegram = episode.get("telegram") or []
    qualities = sorted(
        {q for item in telegram if (q := _file_quality(item))},
        key=_rank,
        reverse=True,
    )
    tags = _file_tags(telegram)
    return {
        "season": int(season_number),
        "episode": int(episode.get("episode_number") or 0),
        "title": str(episode.get("title") or ""),
        "quality": qualities[0] if qualities else None,
        "qualities": qualities,
        **tags,
        "available": bool(telegram),
    }


async def _find_title(media_type: str, content_id: str) -> tuple[dict | None, int | None]:
    collection = "movie" if media_type == "movie" else "tv"
    query: dict
    if re.fullmatch(r"tt\d{5,}", content_id, re.I):
        query = {"imdb_id": content_id.lower()}
    elif content_id.isdigit():
        query = {"tmdb_id": int(content_id)}
    else:
        raise HTTPException(status_code=400, detail="content_id must be a TMDb ID or IMDb ID")

    storage_keys: list[tuple[int, str]] = []
    for key in db.dbs:
        if not str(key).startswith("storage_"):
            continue
        try:
            storage_keys.append((int(str(key).split("_", 1)[1]), key))
        except (ValueError, IndexError):
            continue

    for _index, key in sorted(storage_keys):
        try:
            doc = await db.dbs[key][collection].find_one(
                query,
                {"_id": 0, "tmdb_id": 1, "imdb_id": 1, "title": 1, "title_english": 1,
                 "telegram.quality": 1, "telegram.name": 1, "seasons.season_number": 1,
                 "seasons.episodes.episode_number": 1, "seasons.episodes.title": 1,
                 "seasons.episodes.telegram.quality": 1, "seasons.episodes.telegram.name": 1},
            )
        except Exception as exc:
            LOGGER.warning("[PostersPlus] title lookup failed in %s/%s: %s", key, collection, exc)
            continue
        if doc:
            try:
                index = int(str(key).split("_", 1)[1])
            except (ValueError, IndexError):
                index = None
            return doc, index
    return None, None


@router.get("/title/{media_type}/{content_id}")
async def posterplus_title(
    media_type: str,
    content_id: str,
    x_posterplus_key: str | None = Header(default=None, alias="X-PosterPlus-Key"),
):
    """Return availability and normalized quality; protected by a dedicated shared secret."""
    expected = Telegram.POSTERPLUS_API_KEY
    if not expected:
        raise HTTPException(status_code=503, detail="PostersPlus integration is not configured")
    if not x_posterplus_key or not hmac.compare_digest(x_posterplus_key, expected):
        raise HTTPException(status_code=401, detail="Invalid integration key")

    media_type = media_type.lower()
    if media_type not in ("movie", "series", "tv"):
        raise HTTPException(status_code=400, detail="media_type must be movie or series")
    canonical_type = "movie" if media_type == "movie" else "series"
    doc, db_index = await _find_title("movie" if canonical_type == "movie" else "series", content_id)
    if not doc:
        return {
            "source": "caitlin", "available": False, "media_type": canonical_type,
            "requested_id": content_id, "quality": None, "qualities": [], "visual": [], "audio": [], "episodes": [],
        }

    episodes: list[dict] = []
    if canonical_type == "movie":
        movie_rows = [{
            "qualities": [q for item in (doc.get("telegram") or [])
                          if (q := _file_quality(item))]
        }]
        summary = _quality_summary(movie_rows)
        summary.update(_file_tags(doc.get("telegram") or []))
    else:
        for season in doc.get("seasons") or []:
            season_number = int(season.get("season_number") or 0)
            for episode in season.get("episodes") or []:
                row = _episode_quality(episode, season_number)
                if row["available"]:
                    episodes.append(row)
        # A series-level badge is conservative: only show the highest quality
        # shared by every indexed episode, never a one-episode peak.
        common = None
        if episodes:
            common_set = set(episodes[0]["qualities"])
            for episode in episodes[1:]:
                common_set.intersection_update(episode["qualities"])
            common = sorted(common_set, key=_rank, reverse=True)
        common_visual: set[str] = set(episodes[0]["visual"]) if episodes else set()
        common_audio: set[str] = set(episodes[0]["audio"]) if episodes else set()
        for episode in episodes[1:]:
            common_visual.intersection_update(episode["visual"])
            common_audio.intersection_update(episode["audio"])
        visual_order = ["IMAX Enhanced", "IMAX", "Dolby Vision", "HDR10+", "HDR10", "HDR", "HLG", "SDR"]
        audio_order = ["Dolby Atmos", "DTS:X", "TrueHD", "DTS-HD MA", "DTS-HD", "DTS-ES", "DTS", "Dolby"]
        summary = {
            "quality": common[0] if common else None,
            "qualities": common or [],
            "visual": [x for x in visual_order if x in common_visual],
            "audio": [x for x in audio_order if x in common_audio],
        }

    return {
        "source": "caitlin",
        "available": True,
        "media_type": canonical_type,
        "tmdb_id": doc.get("tmdb_id"),
        "imdb_id": doc.get("imdb_id") or "",
        "title": doc.get("title_english") or doc.get("title") or "",
        "db_index": db_index,
        **summary,
        "episodes": episodes,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
