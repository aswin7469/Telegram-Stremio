"""Web -> bot request hand-off.

The website never creates a request itself. Its Request buttons open the bot with a
``req-…`` start payload, and the bot only runs the request process for users who
have access (owner, approver, active subscriber or a granted token). That keeps
anonymous visitors from spamming the request queue.

Payload format (Telegram allows A-Z a-z 0-9 _ - only):
    req-<m|t>-<id>            title    (m = movie, t = series)
    req-<m|t>-<id>-<s>-<e>    episode  (series only)
where <id> is a TMDB id (digits) or an IMDb id (tt1234567).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Optional

from Backend import db
from Backend.config import Telegram
from Backend.helper.settings_manager import SettingsManager

_PAYLOAD = re.compile(r"^req-([mt])-(tt\d{5,12}|\d{1,10})(?:-(\d{1,3})-(\d{1,4}))?$", re.I)


def build_payload(media_type: str, ident, season=None, episode=None) -> Optional[str]:
    kind = "t" if str(media_type).lower() in ("tv", "series", "t") else "m"
    ident = str(ident or "").strip().lower()
    if not re.fullmatch(r"tt\d{5,12}|\d{1,10}", ident):
        return None
    payload = f"req-{kind}-{ident}"
    if kind == "t" and season is not None and episode is not None:
        try:
            payload += f"-{int(season)}-{int(episode)}"
        except (TypeError, ValueError):
            return None
    return payload


def parse_payload(payload: str) -> Optional[dict]:
    m = _PAYLOAD.match(payload or "")
    if not m:
        return None
    kind, ident, season, episode = m.groups()
    ident = ident.lower()
    base = ident if ident.startswith("tt") else f"tmdb:{'tv' if kind.lower() == 't' else 'movie'}:{ident}"
    media_id = f"{base}:{int(season)}:{int(episode)}" if season is not None else base
    return {
        "media_type": "series" if kind.lower() == "t" else "movie",
        "media_id": media_id,
        "episode": season is not None,
    }


async def user_can_request(user_id: int) -> bool:
    """Owner / approvers always; otherwise an active subscriber or granted token."""
    try:
        uid = int(user_id)
    except (TypeError, ValueError):
        return False
    if uid == Telegram.OWNER_ID or uid in {int(x) for x in (getattr(Telegram, "APPROVER_IDS", []) or [])}:
        return True
    if not SettingsManager.current().subscription:
        return False  # owner-only mode
    now = datetime.utcnow()
    user = await db.get_user(uid)
    if db.is_subscription_active(user, now):
        return True
    token_doc = await db.get_api_token_by_user(uid)
    return bool(token_doc and (token_doc.get("subscription_exempt")
                               or (token_doc.get("expires_at") and token_doc["expires_at"] > now)))


async def upcoming_ott_date(media_id: str) -> Optional[str]:
    """OTT date (ISO) when a title-level request targets a title that releases on OTT within
    the next 30 days. Such titles are not requestable yet (the website greys the button out).
    Fails open: any lookup problem returns None so real requests are never blocked."""
    try:
        from Backend.helper.library_status import get_status
        from Backend.helper.ott_radar import tmdb
        parts = (media_id or "").split(":")
        kind = "tv"
        tmdb_id = None
        if parts[0] == "tmdb" and len(parts) >= 3 and parts[2].isdigit():
            kind = "tv" if parts[1] == "tv" else "movie"
            tmdb_id = int(parts[2])
        elif re.fullmatch(r"tt\d{5,12}", parts[0] or ""):
            found = await tmdb(f"/find/{parts[0]}", external_source="imdb_id")
            if found.get("movie_results"):
                kind, tmdb_id = "movie", found["movie_results"][0].get("id")
            elif found.get("tv_results"):
                kind, tmdb_id = "tv", found["tv_results"][0].get("id")
        if not tmdb_id:
            return None
        ott = (await get_status(kind, tmdb_id)).get("ott_release")
        return ott.get("date") if ott else None
    except Exception:
        return None
