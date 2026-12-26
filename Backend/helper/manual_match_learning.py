"""Persistent, conservative learning from dashboard-corrected TV release names.

Only TV episode releases are generalized across files/seasons. Movie corrections are
not generalized because sequel/remake collisions are too risky.
"""
from __future__ import annotations

import re
from datetime import datetime
from difflib import SequenceMatcher

from Backend.helper.metadata_matcher import normalize_title, _number_signature

_EP_RE = re.compile(r"(?i)\bS(\d{1,2})[ ._-]*E(\d{1,3})(?:\b|$)")
_YEAR_RE = re.compile(r"\b((?:19|20)\d{2})\b")


def _series_title_from_release(value: str) -> tuple[str, int | None] | None:
    text = str(value or "").strip()
    match = _EP_RE.search(text)
    if not match:
        return None
    base = text[:match.start()].strip(" ._-[]()")
    year_match = _YEAR_RE.search(base)
    year = int(year_match.group(1)) if year_match else None
    if year_match:
        base = (base[:year_match.start()] + " " + base[year_match.end():]).strip()
    normalized = normalize_title(base)
    if len(normalized.split()) < 2:
        return None
    return normalized, year


def _qualities(doc: dict, media_type: str):
    if media_type == "movie":
        return list(doc.get("telegram") or [])
    out = []
    for season in doc.get("seasons") or []:
        for episode in season.get("episodes") or []:
            out.extend(episode.get("telegram") or [])
    return out


async def learn_from_manual_correction(db, media_type: str, doc: dict, allowed_names=None) -> int:
    """Persist filename fingerprints for a manually corrected series document."""
    if media_type != "tv" or not doc:
        return 0
    real_imdb = str(doc.get("imdb_id") or "")
    try:
        real_tmdb = int(doc.get("tmdb_id") or 0)
    except (TypeError, ValueError):
        real_tmdb = 0
    if not real_imdb.startswith("tt") and real_tmdb <= 0:
        return 0
    tracking = db.dbs.get("tracking")
    if tracking is None:
        return 0
    rules = tracking["manual_match_rules"]
    saved = 0
    allowed = set(allowed_names) if allowed_names is not None else None
    for quality in _qualities(doc, media_type):
        release_name = quality.get("name") or quality.get("filename") or ""
        if allowed is not None and release_name not in allowed:
            continue
        parsed = _series_title_from_release(release_name)
        if not parsed:
            continue
        source_title, source_year = parsed
        # Store only durable identity information; never store Telegram credentials or links.
        key = f"tv:{doc.get('tmdb_id') or doc.get('imdb_id')}:{source_title}"
        rule = {
            "_id": key,
            "media_type": "tv",
            "source_title": source_title,
            "source_year": source_year,
            "target_tmdb_id": doc.get("tmdb_id"),
            "target_imdb_id": doc.get("imdb_id"),
            "target_title": doc.get("title"),
            "target_year": doc.get("release_year"),
            "updated_at": datetime.utcnow(),
            "source": "dashboard_manual_correction",
        }
        await rules.update_one({"_id": key}, {"$set": rule}, upsert=True)
        saved += 1
    return saved


async def find_learned_series_match(db, parsed_title: str, season, episode, year=None) -> dict | None:
    """Return a learned target only when a TV episode filename strongly matches one rule."""
    if season is None or episode is None:
        return None
    tracking = db.dbs.get("tracking")
    if tracking is None:
        return None
    query_title = normalize_title(parsed_title)
    if len(query_title.split()) < 2:
        return None
    query_numbers = _number_signature(query_title)
    cursor = tracking["manual_match_rules"].find({"media_type": "tv"}).limit(500)
    scored = []
    async for rule in cursor:
        source = normalize_title(rule.get("source_title"))
        if not source or len(source.split()) < 2:
            continue
        source_numbers = _number_signature(source)
        # A sequel/part marker in the series title must agree exactly.
        if query_numbers != source_numbers:
            continue
        source_year = rule.get("source_year") or rule.get("target_year")
        if year and source_year and abs(int(year) - int(source_year)) > 1:
            continue
        ratio = SequenceMatcher(None, query_title, source).ratio()
        q_tokens, s_tokens = set(query_title.split()), set(source.split())
        overlap = len(q_tokens & s_tokens) / max(1, len(q_tokens | s_tokens))
        # Very strict: one-token/generic names and weak token overlap never learn.
        confidence = (0.72 * ratio) + (0.28 * overlap)
        if ratio >= 0.94 and overlap >= 0.86 and confidence >= 0.92:
            scored.append((confidence, rule))
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.06:
        return None
    confidence, rule = scored[0]
    imdb_id = str(rule.get("target_imdb_id") or "")
    try:
        tmdb_id = int(rule.get("target_tmdb_id") or 0)
    except (TypeError, ValueError):
        tmdb_id = 0
    if not imdb_id.startswith("tt") and tmdb_id <= 0:
        return None
    default_id = imdb_id if imdb_id.startswith("tt") else f"tv{tmdb_id}"
    return {
        "default_id": default_id,
        "confidence": round(confidence, 3),
        "target_title": rule.get("target_title"),
        "target_tmdb_id": rule.get("target_tmdb_id"),
    }
