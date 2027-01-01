"""Needs-review flags for uncertain metadata matches.

A flag lives on the media doc as
    needs_review: {"reasons": [{"code", "text"}], "candidates": [...], "at": datetime, "source": "ingest"|"scan"}
The title stays visible in Stremio; auto catalogs skip language/OTT tags for it.
"Match is correct" clears the flag and stores review_ok: true (never flagged again);
re-matching from the edit page stores manual_match_at (also never flagged again).
"""
from __future__ import annotations

import asyncio
import re
import time
from datetime import datetime
from html import escape
from typing import Any, Dict, List, Optional

from Backend.helper.bounded import BoundedDict
from Backend.helper.database import iter_docs_snapshot
from Backend.logger import LOGGER

REVIEW_FIELD = "needs_review"
#----- Fields that mean a person already looked at / fixed this title
MANUAL_FIELDS = ("review_ok", "manual_match_at", "manually_edited_at", "manual_add_at")

_GENERIC_EP_RE = re.compile(r"^S\d+E\d+$", re.I)
_NOTIFY_DELAY = 30
_NOTIFY_MAX_TITLES = 15


def is_flagged(doc: Optional[dict]) -> bool:
    return bool(doc) and bool(doc.get(REVIEW_FIELD)) and not doc.get("review_ok")


def is_manually_settled(doc: dict) -> bool:
    return any(doc.get(f) for f in MANUAL_FIELDS)


def _clean_review(review: dict, source: str) -> dict:
    reasons = [
        {"code": str(r.get("code") or "")[:30], "text": str(r.get("text") or "")[:300]}
        for r in (review.get("reasons") or [])[:5] if isinstance(r, dict)
    ]
    candidates = []
    for c in (review.get("candidates") or [])[:5]:
        if not isinstance(c, dict):
            continue
        candidates.append({
            "source": str(c.get("source") or "")[:20],
            "title": str(c.get("title") or "")[:200],
            "year": c.get("year") if isinstance(c.get("year"), int) else None,
            "lang": str(c.get("lang") or "")[:8],
            "poster": str(c.get("poster") or "")[:500],
            "tmdb_id": c.get("tmdb_id") if isinstance(c.get("tmdb_id"), int) else None,
            "imdb_id": str(c.get("imdb_id") or "")[:20] or None,
        })
    files = [str(n)[:300] for n in (review.get("files") or [])[:25] if n]
    return {"reasons": reasons, "candidates": candidates, "files": files,
            "at": datetime.utcnow(), "source": source}


#----- Every file of a title as {id, name, label}
def media_files(doc: Optional[dict]) -> List[Dict[str, str]]:
    doc = doc or {}
    out = [{"id": q.get("id"), "name": q.get("name") or "Unnamed file", "label": q.get("quality") or ""}
           for q in doc.get("telegram") or []]
    for season in doc.get("seasons") or []:
        for ep in season.get("episodes") or []:
            label = f"S{int(season.get('season_number') or 0):02d}E{int(ep.get('episode_number') or 0):02d}"
            out += [{"id": q.get("id"), "name": q.get("name") or "Unnamed file",
                     "label": f"{label} {q.get('quality') or ''}".strip()} for q in ep.get("telegram") or []]
    return [f for f in out if f["id"]]


#----- The files a title's review flag is about (a single-file title needs no record)
def review_files(doc: Optional[dict]) -> List[Dict[str, str]]:
    files = media_files(doc)
    names = set(((doc or {}).get(REVIEW_FIELD) or {}).get("files") or [])
    return [f for f in files if f["name"] in names] or (files if len(files) == 1 else [])


#----- Drop these files from the review flag; the flag goes when none are left
async def clear_review_files(db, media_type: str, tmdb_id: int, db_index: int, names: set) -> None:
    col = db.dbs[f"storage_{int(db_index)}"]["tv" if media_type == "tv" else "movie"]
    doc = await col.find_one({"tmdb_id": int(tmdb_id)}, {REVIEW_FIELD: 1})
    review = (doc or {}).get(REVIEW_FIELD)
    if not review:
        return
    left = [n for n in review.get("files") or [] if n not in names]
    if left:
        await col.update_one({"_id": doc["_id"]}, {"$set": {f"{REVIEW_FIELD}.files": left}})
    else:
        #----- Not review_ok: a later doubtful upload can still flag this title
        await col.update_one({"_id": doc["_id"]}, {"$unset": {REVIEW_FIELD: ""}})


def _storage_collections(db, collection_name: str):
    for key in sorted(k for k in db.dbs if str(k).startswith("storage_")):
        yield int(str(key).split("_", 1)[1]), db.dbs[key][collection_name]


#----- Ingestion: store the review info metadata() returned on the doc that was just written.
#----- Only the first flag of a doc notifies, so a 50-episode season sends one message.
async def flag_after_insert(db, metadata_info: dict, media_id) -> bool:
    review = (metadata_info or {}).get("match_review")
    if not review or not media_id:
        return False
    collection_name = "tv" if metadata_info.get("media_type") == "tv" else "movie"
    projection = {f: 1 for f in (REVIEW_FIELD, "title", "release_year", "tmdb_id", "telegram", "seasons", *MANUAL_FIELDS)}
    for db_index, col in _storage_collections(db, collection_name):
        doc = await col.find_one({"_id": media_id}, projection)
        if not doc:
            continue
        if is_manually_settled(doc):
            return False
        file_name = str(metadata_info.get("file_name") or "")[:300]
        if doc.get(REVIEW_FIELD):
            #----- Already flagged: remember this file too
            if file_name and len(doc[REVIEW_FIELD].get("files") or []) < 25:
                await col.update_one({"_id": media_id}, {"$addToSet": {f"{REVIEW_FIELD}.files": file_name}})
            return False
        await col.update_one({"_id": media_id}, {"$set": {REVIEW_FIELD: _clean_review(
            {**review, "files": [file_name]}, "ingest")}})
        LOGGER.info(f"[REVIEW] flagged '{doc.get('title')}' ({collection_name} {doc.get('tmdb_id')}) for review")
        queue_owner_notice(doc, collection_name, review, db_index)
        return True
    return False


async def set_flag(db, collection_name: str, doc: dict, db_index: int, review: dict, source: str = "scan") -> bool:
    col = db.dbs[f"storage_{int(db_index)}"][collection_name]
    result = await col.update_one(
        {"_id": doc["_id"], "review_ok": {"$ne": True}},
        {"$set": {REVIEW_FIELD: _clean_review(review, source)}},
    )
    return bool(result.modified_count)


#----- "Match is correct": clear the flag and never flag this title again
async def mark_review_ok(db, media_type: str, tmdb_id: int, db_index: int) -> bool:
    col = db.dbs[f"storage_{int(db_index)}"]["tv" if media_type == "tv" else "movie"]
    result = await col.update_one(
        {"tmdb_id": int(tmdb_id)},
        {"$set": {"review_ok": True, "review_ok_at": datetime.utcnow()}, "$unset": {REVIEW_FIELD: ""}},
    )
    return bool(result.matched_count)


#----- A person re-matched / edited the title: clear any flag and remember it
async def mark_manual(db, media_type: str, tmdb_id: int, db_index: int, field: str = "manual_match_at") -> None:
    try:
        col = db.dbs[f"storage_{int(db_index)}"]["tv" if media_type == "tv" else "movie"]
        await col.update_one(
            {"tmdb_id": int(tmdb_id)},
            {"$set": {field: datetime.utcnow(), "review_ok": True}, "$unset": {REVIEW_FIELD: ""}},
        )
    except Exception as e:
        LOGGER.warning(f"[REVIEW] could not record manual change for {media_type} {tmdb_id}: {e}")


# ── Owner notification (batched) ─────────────────────────────────────────────

_notified = BoundedDict(2000)
_pending: List[str] = []
#----- Button data ("m:1:123") for each pending entry, in the same order
_pending_keys: List[str] = []
_notify_task: Optional[asyncio.Task] = None


def queue_owner_notice(doc: dict, collection_name: str, review: dict, db_index: int = 1) -> None:
    global _notify_task
    key = (collection_name, doc.get("tmdb_id"))
    if key in _notified:
        return
    _notified[key] = True
    reason = ((review.get("reasons") or [{}])[0] or {}).get("text") or "uncertain match"
    year = f" ({doc.get('release_year')})" if doc.get("release_year") else ""
    #----- Prefer the file that raised the flag over whichever one the title lists first
    file_name = next((str(n).strip() for n in review.get("files") or [] if n), "") or next(
        (str(q.get("name")).strip() for q in (doc.get("telegram") or []) if isinstance(q, dict) and q.get("name")),
        "",
    )
    if not file_name:
        for season in doc.get("seasons") or []:
            for episode in season.get("episodes") or []:
                file_name = next(
                    (str(q.get("name")).strip() for q in (episode.get("telegram") or []) if isinstance(q, dict) and q.get("name")),
                    "",
                )
                if file_name:
                    break
            if file_name:
                break
    icon = "📺" if collection_name == "tv" else "🎬"
    line = f"{icon} <b>{escape(str(doc.get('title') or 'Unknown'))}</b>{year}\n❓ <b>Why:</b> {escape(str(reason))}"
    if file_name:
        line += f"\n📄 <b>File:</b> <code>{escape(file_name)}</code>"
    _pending.append(line)
    _pending_keys.append(f"{'t' if collection_name == 'tv' else 'm'}:{db_index}:{doc.get('tmdb_id')}")
    if _notify_task is None or _notify_task.done():
        try:
            _notify_task = asyncio.get_running_loop().create_task(_flush_notices())
        except RuntimeError:
            _pending.clear()


def _shown_entries(entries: List[str]) -> List[str]:
    #----- Whole entries only, so the HTML stays valid under Telegram's 4096 limit
    shown, size = [], 0
    for entry in entries[:_NOTIFY_MAX_TITLES]:
        size += len(entry) + 2
        if shown and size > 3500:
            break
        shown.append(entry)
    return shown


def review_notice_text(entries: List[str]) -> str:
    shown = _shown_entries(entries)
    count = len(entries)
    if len(shown) > 1:
        shown = [f"<b>{i}.</b> {entry}" for i, entry in enumerate(shown, 1)]
    parts = [f"⚠️ <b>{count} title{'' if count == 1 else 's'} to review</b>\nThe match may be wrong.", *shown]
    if count > len(shown):
        parts.append(f"➕ <i>{count - len(shown)} more in the dashboard</i>")
    parts.append("<i>Still visible in Stremio. Approve, decline, or fix the match in the dashboard.</i>")
    return "\n\n".join(parts)


async def _flush_notices() -> None:
    await asyncio.sleep(_NOTIFY_DELAY)
    queued, keys = list(_pending), list(_pending_keys)
    _pending.clear()
    _pending_keys.clear()
    if not queued:
        return
    text = review_notice_text(queued)
    try:
        from pyrogram.enums import ParseMode
        from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

        import Backend.pyrofork.bot as botmod
        from Backend.config import Telegram
        from Backend.helper.settings_manager import SettingsManager

        bot = getattr(botmod, "StreamBot", None)
        if bot is None or not Telegram.OWNER_ID:
            return
        base_url = str(getattr(Telegram, "BASE_URL", "") or SettingsManager.current().base_url or "").rstrip("/")
        keys = keys[:len(_shown_entries(queued))]
        rows = []
        for i, key in enumerate(keys, 1):
            number = f" {i}" if len(keys) > 1 else ""
            rows.append([
                InlineKeyboardButton(f"✅ Approve{number}", callback_data=f"mrv:ok:{key}"),
                InlineKeyboardButton(f"❌ Decline{number}", callback_data=f"mrv:no:{key}"),
            ])
        if base_url:
            rows.append([InlineKeyboardButton("🗂 Open Media Dashboard", url=f"{base_url}/media/manage?review=1")])
        keyboard = InlineKeyboardMarkup(rows) if rows else None
        await bot.send_message(
            int(Telegram.OWNER_ID), text, parse_mode=ParseMode.HTML,
            reply_markup=keyboard, disable_web_page_preview=True,
        )
    except Exception as e:
        LOGGER.warning(f"[REVIEW] could not notify the owner: {e}")


# ── Library scan helpers (DB-only signals) ───────────────────────────────────

def _file_names(doc: dict, limit: int = 3) -> List[str]:
    names: List[str] = []
    for q in doc.get("telegram") or []:
        if q.get("name"):
            names.append(q["name"])
    for season in doc.get("seasons") or []:
        for ep in season.get("episodes") or []:
            for q in ep.get("telegram") or []:
                if q.get("name"):
                    names.append(q["name"])
    #----- Spread the sample over the library entry (first, middle, last file)
    if len(names) > limit:
        step = (len(names) - 1) / (limit - 1)
        names = [names[round(i * step)] for i in range(limit)]
    return names


def generic_episode_ratio(doc: dict) -> tuple[int, int]:
    total = generic = 0
    for season in doc.get("seasons") or []:
        if int(season.get("season_number") or 0) <= 0:
            continue
        for ep in season.get("episodes") or []:
            total += 1
            if _GENERIC_EP_RE.match(str(ep.get("title") or "").strip()):
                generic += 1
    return generic, total


def _parsed_files(doc: dict) -> List[dict]:
    from Backend.helper.metadata.parse import parse_media_name
    from Backend.helper.pyro import clean_filename

    out = []
    for name in _file_names(doc):
        try:
            out.append(parse_media_name(clean_filename(name)))
        except Exception:
            continue
    return out


def indian_only_files(parsed: List[dict]) -> bool:
    from Backend.helper.metadata.hints import build_hints

    if not parsed:
        return False
    votes = [build_hints(p)["indian"] for p in parsed]
    return sum(votes) * 2 > len(votes)


async def indian_twin(title: str, media_type: str, doc: dict) -> Optional[dict]:
    """Same-name Indian TMDB title other than the stored one (cached TMDB search)."""
    from Backend.helper.metadata.matching import is_exact
    from Backend.helper.metadata.providers import tmdb

    cands = await tmdb.search_candidates(title, "movie" if media_type == "movie" else "tv", None)
    for c in cands:
        if is_exact(c) and c.get("indian") and str(c.get("id")) != str(doc.get("tmdb_id")):
            return c
    return None


async def scan_doc(doc: dict, media_type: str) -> Optional[dict]:
    """Review dict ({reasons, candidates}) when DB-only signals say the match is wrong, else None."""
    from Backend.helper.metadata.common import title_similarity, EXACT_NAME
    from Backend.helper.metadata.hints import INDIAN_LANGS, hints_label, build_hints
    from Backend.helper.metadata.matching import public_candidate

    reasons: List[dict] = []
    candidates: List[dict] = []

    #----- (a) mostly placeholder episode titles: the provider did not know these episodes
    if media_type == "tv":
        generic, total = generic_episode_ratio(doc)
        if total >= 2 and generic * 2 >= total:
            reasons.append({
                "code": "episode_missing",
                "text": f"{generic} of {total} episodes have no real title (e.g. 'S01E01'): the matched show may be wrong.",
            })

    #----- GuessIt is CPU-bound: parse off the event loop so streaming stays responsive
    parsed = await asyncio.to_thread(_parsed_files, doc)

    #----- (b) Indian-only files on a non-Indian title, while a same-name Indian title exists
    lang = str(doc.get("original_language") or "").lower()
    if parsed and lang and lang not in INDIAN_LANGS and indian_only_files(parsed):
        file_title = next((p.get("title") for p in parsed if p.get("title")), None) or doc.get("title")
        twin = await indian_twin(file_title, media_type, doc) if file_title else None
        if twin:
            hints = build_hints(parsed[0])
            reasons.append({
                "code": "hint_mismatch",
                "text": (
                    f"Files look Indian ({hints_label(hints) or 'Indian audio/platform'}) but the title is '{lang}'; "
                    f"an Indian title with the same name exists ('{twin.get('title')}' {twin.get('year') or ''})."
                ),
            })
            candidates.append(public_candidate(twin))

    #----- (c) filename year differs from the stored year
    stored_year = doc.get("release_year") or 0
    for p in parsed:
        year, ftitle = p.get("year"), p.get("title")
        if not (year and stored_year and ftitle) or isinstance(year, list):
            continue
        try:
            diff = int(year) - int(stored_year)
        except (TypeError, ValueError):
            continue
        if diff:
            reasons.append({
                "code": "year_mismatch",
                "text": f"File says '{ftitle}' ({year}) but the title is '{doc.get('title')}' ({stored_year}).",
            })
            break

    if not reasons:
        return None
    return {"reasons": reasons, "candidates": candidates}


# ── Background managers (progress like helper/scan_manager.py) ────────────────

def _now() -> float:
    return time.time()


class _BackgroundJob:
    label = "job"

    def __init__(self) -> None:
        self._db = None
        self._task: Optional[asyncio.Task] = None
        self._cancel = False
        self._lock = asyncio.Lock()
        self.state: Dict[str, Any] = self._blank_state()

    @staticmethod
    def _blank_state() -> Dict[str, Any]:
        return {
            "status": "idle", "scanned": 0, "total": 0, "changed": 0, "skipped": 0,
            "entries": [], "started_at": 0.0, "finished_at": 0.0, "error": None,
        }

    def bind_db(self, db) -> None:
        self._db = db

    def get_status(self) -> Dict[str, Any]:
        from Backend.helper.scan_manager import _fmt_elapsed

        s = self.state
        elapsed = 0.0
        if s["started_at"]:
            elapsed = max(0.0, (s["finished_at"] or _now()) - s["started_at"])
        total = int(s.get("total") or 0)
        return {
            "status": s["status"],
            "is_running": s["status"] == "running",
            "scanned": s["scanned"],
            "total": total,
            "progress": round(s["scanned"] / total * 100) if total else 0,
            "changed": s["changed"],
            "skipped": s["skipped"],
            "entries": list(s["entries"][-200:]),
            "elapsed": _fmt_elapsed(elapsed),
            "error": s["error"],
        }

    async def start(self, db=None) -> Dict[str, Any]:
        if db is not None:
            self._db = db
        async with self._lock:
            if self.state["status"] == "running":
                return {"ok": False, "message": f"{self.label} is already running."}
            self.state = self._blank_state()
            self.state["status"] = "running"
            self.state["started_at"] = _now()
            self._cancel = False
            self._task = asyncio.create_task(self._run())
            return {"ok": True, "message": f"{self.label} started.", "status": self.get_status()}

    async def cancel(self) -> Dict[str, Any]:
        if self.state["status"] != "running":
            return {"ok": False, "message": f"No {self.label.lower()} is running."}
        self._cancel = True
        return {"ok": True, "message": "Stop requested."}

    async def _count(self) -> int:
        total = 0
        for i in range(1, self._db.current_db_index + 1):
            storage = self._db.dbs.get(f"storage_{i}")
            if storage is not None:
                total += await storage["movie"].count_documents({}) + await storage["tv"].count_documents({})
        return total

    async def _iter(self, projection: Optional[dict] = None):
        for i in range(1, self._db.current_db_index + 1):
            storage = self._db.dbs.get(f"storage_{i}")
            if storage is None:
                continue
            for collection_name in ("movie", "tv"):
                async for doc in iter_docs_snapshot(storage[collection_name], {}, projection):
                    if self._cancel:
                        return
                    yield i, collection_name, doc

    async def _run(self) -> None:
        s = self.state
        try:
            s["total"] = await self._count()
            await self._work()
            s["status"] = "cancelled" if self._cancel else "completed"
            LOGGER.info(f"[REVIEW] {self.label} {s['status']}: {s['changed']} changed of {s['scanned']} scanned")
        except asyncio.CancelledError:
            s["status"] = "cancelled"
            raise
        except Exception as e:
            s["status"] = "error"
            s["error"] = str(e)
            LOGGER.error(f"[REVIEW] {self.label} error: {e}")
        finally:
            s["finished_at"] = _now()

    async def _work(self) -> None:
        raise NotImplementedError


def _entry(db_index: int, collection_name: str, doc: dict, text: str) -> dict:
    return {
        "title": doc.get("title") or "Unknown",
        "year": doc.get("release_year"),
        "media_type": collection_name,
        "tmdb_id": doc.get("tmdb_id"),
        "db_index": db_index,
        "text": text,
    }


class WrongMatchScan(_BackgroundJob):
    """Flags docs whose stored data contradicts their files. Safe to rerun: already
    flagged, review_ok and manually fixed docs are skipped; ids are never changed."""
    label = "Wrong-match scan"

    async def _work(self) -> None:
        s = self.state
        async for db_index, collection_name, doc in self._iter():
            s["scanned"] += 1
            if doc.get(REVIEW_FIELD) or is_manually_settled(doc):
                s["skipped"] += 1
                continue
            try:
                review = await scan_doc(doc, collection_name)
            except Exception as e:
                LOGGER.warning(f"[REVIEW] scan failed for {doc.get('title')}: {e}")
                continue
            if review and await set_flag(self._db, collection_name, doc, db_index, review, "scan"):
                s["changed"] += 1
                s["entries"].append(_entry(db_index, collection_name, doc, review["reasons"][0]["text"]))
            if s["scanned"] % 50 == 0:
                await asyncio.sleep(0)


class LanguageFixJob(_BackgroundJob):
    """Refreshes original_language / origin_country / release_year from TMDB (by IMDb id)
    for docs with missing/suspect language data, then re-runs auto tagging for them."""
    label = "Language data fix"

    async def _work(self) -> None:
        from Backend.helper.auto_catalog import sync_single_media
        from Backend.helper.metadata.providers import tmdb

        s = self.state
        projection = {
            "title": 1, "release_year": 1, "tmdb_id": 1, "imdb_id": 1, "original_language": 1,
            "origin_country": 1, "telegram.name": 1, "seasons.episodes.telegram.name": 1,
        }
        async for db_index, collection_name, doc in self._iter(projection):
            s["scanned"] += 1
            lang = str(doc.get("original_language") or "").lower()
            year_missing = not doc.get("release_year")
            if not year_missing:
                if lang not in ("", "en"):
                    continue
                if not indian_only_files(await asyncio.to_thread(_parsed_files, doc)):
                    continue
            media_type = "tv" if collection_name == "tv" else "movie"
            item = await tmdb.find_by_imdb(doc.get("imdb_id"), media_type)
            if item is None:
                s["skipped"] += 1
                continue
            update: Dict[str, Any] = {}
            new_lang = getattr(item, "original_language", None)
            if new_lang and new_lang != lang:
                update["original_language"] = new_lang
            countries = list(getattr(item, "origin_country", None) or [])
            if countries and countries != list(doc.get("origin_country") or []):
                update["origin_country"] = countries
            if year_missing:
                _, r_year = tmdb.tmdb_title_year(item, media_type)
                if r_year:
                    update["release_year"] = int(r_year)
            if not update:
                continue
            col = self._db.dbs[f"storage_{db_index}"][collection_name]
            await col.update_one({"_id": doc["_id"]}, {"$set": update})
            s["changed"] += 1
            changes = ", ".join(f"{k}={v}" for k, v in update.items())
            s["entries"].append(_entry(db_index, collection_name, doc, changes))
            try:
                await sync_single_media(self._db, tmdb_id=doc.get("tmdb_id"), media_type=media_type)
            except Exception as e:
                LOGGER.warning(f"[REVIEW] re-tag failed for {doc.get('title')}: {e}")


wrong_match_scan = WrongMatchScan()
language_fix_job = LanguageFixJob()
