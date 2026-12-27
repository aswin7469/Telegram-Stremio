"""Episode coverage: compare uploaded episodes (DB) vs full season list (Cinemeta).

Cinemeta needs no API key (the repo already uses it as a fallback), so this works
even without a TMDB key configured. Results are cached on the media doc under
`coverage_map` to avoid hitting Cinemeta on every view.
"""
import re
from typing import Dict, List, Optional

from Backend.helper.metadata import COMBINED_EPISODE_BASE, COMBINED_SEASON
from Backend.helper.metadata.providers.cinemeta import get_detail
from Backend.logger import LOGGER

# Bump when the shape / meaning of the cached coverage_map changes.
COVERAGE_VERSION = 3
_RANGE_RE = re.compile(r"E(\d{1,4})\s*-\s*E(\d{1,4})", re.IGNORECASE)


async def _cinemeta_season_episodes(imdb_id: str) -> Dict[int, List[int]]:
    """Return {season_number: sorted list of episode numbers} from Cinemeta.

    Specials (season 0) are excluded. Returns {} on any failure.
    """
    out: Dict[int, List[int]] = {}
    try:
        detail = await get_detail(imdb_id=imdb_id, media_type="series")
        videos = (detail or {}).get("videos") or []
        for v in videos:
            try:
                s = int(v.get("season") or 0)
                e = int(v.get("episode") or 0)
            except (TypeError, ValueError):
                continue
            if s <= 0 or e <= 0:
                continue
            out.setdefault(s, []).append(e)
        for s in out:
            out[s] = sorted(set(out[s]))
    except Exception as e:
        LOGGER.warning(f"[COVERAGE] Cinemeta lookup failed for {imdb_id}: {e}")
    return out


async def _tmdb_season_episodes(tmdb_id) -> Dict[int, List[int]]:
    """Fallback expected episode map from TMDB season counts."""
    out: Dict[int, List[int]] = {}
    try:
        from Backend.helper.metadata.providers import tmdb
        detail = await tmdb.details("tv", int(tmdb_id))
        for season in (getattr(detail, "seasons", None) or []):
            try:
                number = int(getattr(season, "season_number", 0) or 0)
                count = int(getattr(season, "episode_count", 0) or 0)
            except (TypeError, ValueError):
                continue
            if number > 0 and count > 0:
                out[number] = list(range(1, count + 1))
    except Exception as exc:
        LOGGER.warning(f"[COVERAGE] TMDB lookup failed for {tmdb_id}: {exc}")
    return out


def combined_packs(doc: dict) -> Dict[int, dict]:
    """Combined files live in the Specials season (season 0, episode 1000+N).

    Returns {season_number: {"full": bool, "ranges": [(start, end), ...]}}.
    A quality label ending in "Full" is a whole-season pack, "E01-E05" a range.
    """
    packs: Dict[int, dict] = {}
    for season in (doc.get("seasons") or []):
        try:
            if int(season.get("season_number") or 0) != COMBINED_SEASON:
                continue
        except (TypeError, ValueError):
            continue
        for ep in (season.get("episodes") or []):
            try:
                n = int(ep.get("episode_number") or 0) - COMBINED_EPISODE_BASE
            except (TypeError, ValueError):
                continue
            if n <= 0 or not ep.get("telegram"):
                continue
            pack = packs.setdefault(n, {"full": False, "ranges": []})
            for f in ep.get("telegram") or []:
                # Quality normally carries the normalized range label. Fall back
                # to the filename for older/manual records where it does not.
                label = str((f or {}).get("quality") or "")
                filename = str((f or {}).get("name") or "")
                m = _RANGE_RE.search(label) or _RANGE_RE.search(filename)
                if m:
                    a, b = int(m.group(1)), int(m.group(2))
                    if a <= b:
                        pack["ranges"].append((a, b))
                else:
                    pack["full"] = True
    return packs


def pack_covers(pack: Optional[dict], episode: int) -> bool:
    if not pack:
        return False
    return bool(pack.get("full")) or any(a <= episode <= b for a, b in pack.get("ranges") or [])


def _db_uploaded_episodes(doc: dict) -> Dict[int, set]:
    """Return {season_number: set(episode_numbers)} that have a telegram upload."""
    out: Dict[int, set] = {}
    for season in (doc.get("seasons") or []):
        try:
            s = int(season.get("season_number") or 0)
        except (TypeError, ValueError):
            continue
        if s <= 0:
            continue
        eps = set()
        for ep in (season.get("episodes") or []):
            if not ep.get("telegram"):
                continue
            try:
                e = int(ep.get("episode_number") or 0)
            except (TypeError, ValueError):
                continue
            if e > 0:
                eps.add(e)
        if eps:
            out[s] = eps
    return out


async def compute_coverage(doc: dict, *, refresh: bool = False) -> dict:
    """Compute episode coverage for a TV doc.

    Returns:
        {
            "coverage_pct": float,
            "total_expected": int,
            "total_have": int,
            "seasons": [{"n": int, "total": int, "have": int, "missing": [int, ...]}],
        }
    Cached in doc["coverage_map"] unless refresh=True.
    """
    imdb_id = doc.get("imdb_id") or ""
    tmdb_id = doc.get("tmdb_id")
    identity_key = imdb_id or (f"tmdb:{tmdb_id}" if tmdb_id else "")
    if not identity_key:
        return {"coverage_pct": 0.0, "total_expected": 0, "total_have": 0, "seasons": []}

    # Serve from cache unless a refresh was requested.
    cached = doc.get("coverage_map") or {}
    if (not refresh and cached.get("identity_key") == identity_key and cached.get("seasons")
            and cached.get("version") == COVERAGE_VERSION):
        return {k: v for k, v in cached.items() if k not in ("identity_key", "version")}

    full = await _cinemeta_season_episodes(imdb_id) if imdb_id else {}
    if not full and tmdb_id:
        full = await _tmdb_season_episodes(tmdb_id)
    have = _db_uploaded_episodes(doc)
    packs = combined_packs(doc)

    seasons_out: List[dict] = []
    total_expected = 0
    total_have = 0
    for s in sorted(full.keys()):
        expected = full[s]
        got = have.get(s, set())
        pack = packs.get(s)
        # Episodes inside a combined file (full season or E01-E05 range) count as present.
        have_count = sum(1 for e in expected if e in got or pack_covers(pack, e))
        missing = [e for e in expected if e not in got and not pack_covers(pack, e)]
        total_expected += len(expected)
        total_have += have_count
        seasons_out.append({
            "n": s,
            "total": len(expected),
            "have": have_count,
            "missing": missing,
            "combined": bool(pack),
        })

    pct = round(100.0 * total_have / total_expected, 1) if total_expected else 0.0
    result = {
        "coverage_pct": pct,
        "total_expected": total_expected,
        "total_have": total_have,
        "seasons": seasons_out,
    }

    # Persist cache onto the doc for next time.
    try:
        from Backend import db
        _id = doc.get("_id")
        if isinstance(_id, str):
            try:
                from bson import ObjectId
                _id = ObjectId(_id)
            except Exception:
                pass
        await db.dbs[f"storage_{int(doc.get('db_index', 1))}"]["tv"].update_one(
            {"_id": _id},
            {"$set": {"coverage_map": {**result, "identity_key": identity_key, "version": COVERAGE_VERSION}}},
        )
    except Exception as e:
        LOGGER.warning(f"[COVERAGE] cache write failed for {identity_key}: {e}")
    return result
