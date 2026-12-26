import asyncio
import time

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from Backend.helper.library import (
    get_filter_chips,
    get_library_item_details,
    get_library_stats,
    get_missing_details,
    get_title_landing,
    query_library_list,
)
from Backend.helper.library_tmdb import get_related
from Backend.fastapi.routes.template_routes import templates, _base_context
from Backend.pyrofork.bot import get_streambot_url
from Backend.logger import LOGGER

router = APIRouter(tags=["Public Library"])


async def _render_library(request: Request, initial: dict | None = None, og: dict | None = None, status_code: int = 200):
    """Render the public library page, optionally pre-opening one title."""
    try:
        ctx = _base_context(request)
        ctx["brand_name"] = "Caitlin Stream"
        # Chips mirror Caitlin's visible "Language" auto-catalogues.
        ctx["language_filters"] = await get_filter_chips()
        ctx["initial"] = initial
        ctx["og"] = og
        try:
            ctx["bot_url"] = get_streambot_url() or "https://t.me/"
        except Exception:
            ctx["bot_url"] = "https://t.me/"
        # Starlette's current TemplateResponse API expects request/name/context.
        # Passing positional arguments here is incompatible with newer Starlette
        # releases and can turn the public page into an HTTP 500.
        return templates.TemplateResponse(
            request=request,
            name="library.html",
            context=ctx,
            status_code=status_code,
        )
    except Exception:
        LOGGER.exception("[Library] Failed to render public library page")
        raise


@router.get("/library", response_class=HTMLResponse)
async def library_page(request: Request):
    """Public, searchable Caitlin media-library explorer."""
    return await _render_library(request)


# Light per-IP limit for shareable title links, so the TMDB lookup behind them
# cannot be hammered with random ids. Cached titles do not touch TMDB at all.
_TITLE_HITS: dict[str, list[float]] = {}
_TITLE_LIMIT = 60       # requests
_TITLE_WINDOW = 60.0    # seconds


def _title_rate_ok(request: Request) -> bool:
    fwd = request.headers.get("x-forwarded-for", "")
    ip = (fwd.split(",")[0].strip() if fwd else "") or (request.client.host if request.client else "?")
    now = time.monotonic()
    hits = [t for t in _TITLE_HITS.get(ip, []) if now - t < _TITLE_WINDOW]
    if len(hits) >= _TITLE_LIMIT:
        _TITLE_HITS[ip] = hits
        return False
    hits.append(now)
    _TITLE_HITS[ip] = hits
    if len(_TITLE_HITS) > 5000:
        for k in [k for k, v in _TITLE_HITS.items() if not v or now - v[-1] > _TITLE_WINDOW]:
            _TITLE_HITS.pop(k, None)
    return True


@router.get("/title/{media_type}/{tmdb_id}", response_class=HTMLResponse)
async def title_page(request: Request, media_type: str, tmdb_id: int):
    """Shareable link to one title: opens it on the library page, in Caitlin or not.

    The server adds Open Graph tags (title, description, poster) so WhatsApp and
    Telegram show a preview; the page itself then opens the title in the drawer.
    """
    from Backend.helper.settings_manager import SettingsManager

    if media_type not in ("movie", "tv", "series"):
        raise HTTPException(status_code=404, detail="Unknown media type.")
    col = "tv" if media_type in ("tv", "series") else "movie"
    if not _title_rate_ok(request):
        return HTMLResponse("Too many requests. Please try again in a minute.", status_code=429)

    info = await get_title_landing(col, tmdb_id)
    if not info:
        return await _render_library(
            request, initial={"notfound": True, "media_type": col, "tmdb_id": tmdb_id}, status_code=404
        )

    origin = SettingsManager.current().base_url or str(request.base_url).rstrip("/")
    poster = info.get("poster") or ""
    if poster.startswith("/"):
        poster = origin + poster
    year = f" ({info['year']})" if info.get("year") else ""
    desc = (info.get("overview") or "").strip()
    if len(desc) > 200:
        desc = desc[:197].rstrip() + "..."
    if not desc:
        desc = "Open this title on Caitlin Stream."
    og = {
        "title": f"{info['title']}{year} \u00b7 Caitlin Stream",
        "description": desc,
        "image": poster,
        "url": f"{origin}/title/{col}/{info['tmdb_id']}",
    }
    initial = {
        "key": info.get("key"),
        "in_library": bool(info.get("in_library")),
        "media_type": col,
        "tmdb_id": info["tmdb_id"],
        "imdb_id": info.get("imdb_id") or "",
        "title": info["title"],
        "year": info.get("year") or "",
        "poster": poster,
        "overview": info.get("overview") or "",
        "rating": info.get("rating"),
    }
    return await _render_library(request, initial=initial, og=og)


@router.get("/api/library/list")
async def public_library_list(
    type: str = Query("movie", pattern="^(all|movie|tv|series)$"),
    filter: str = Query("all"),
    sort: str = Query("trending", pattern="^(trending|popular|recent|latest|ott_upcoming|ott_latest)$"),
    q: str = Query("", max_length=120),
    page: int = Query(1, ge=1),
    page_size: int = Query(36, ge=1, le=100),
    fast: int = Query(0, ge=0, le=1),
):
    """Paginated library cards. Search ignores filter/sort; chips are catalogues.

    ``fast=1`` skips the (slower) not-in-library lookup on searches; the page then
    fetches those from /api/library/search-missing and appends them.
    """
    try:
        res = await query_library_list(
            media_type=type,
            filter_tag=filter,
            sort_by=sort,
            query=q,
            page=page,
            page_size=page_size,
            with_missing=not fast,
        )
        if isinstance(res, dict) and res.get("items"):
            res = {**res, "items": await _apply_listing_posters(res["items"])}
        return res
    except Exception as exc:
        LOGGER.exception("[Library API] List request failed")
        raise HTTPException(status_code=500, detail="Failed to load library items.") from exc


@router.get("/api/library/search-missing")
async def public_library_search_missing(
    q: str = Query("", max_length=120),
    type: str = Query("all", pattern="^(all|movie|tv|series)$"),
):
    """Titles matching a search that are not in the library (loaded after the fast results)."""
    from Backend.helper.library import search_missing
    try:
        return {"items": await _apply_listing_posters(await search_missing(q, type))}
    except Exception:
        LOGGER.exception("[Library API] Missing search failed")
        return {"items": []}


@router.get("/api/library/stats")
async def public_library_stats():
    """Ledger totals, fetched separately so they never delay the grid."""
    try:
        return await get_library_stats()
    except Exception as exc:
        LOGGER.exception("[Library API] Stats request failed")
        raise HTTPException(status_code=500, detail="Failed to load library stats.") from exc


async def _apply_listing_posters(items: list[dict]) -> list[dict]:
    """Apply the configured listing poster provider to library grid cards."""
    if not items:
        return items
    from Backend.helper.poster_provider import _poster_url, _apply_fanart
    from Backend.helper.settings_manager import SettingsManager

    settings = SettingsManager.current()
    out = []
    for item in items:
        card = dict(item)
        raw_type = card.get("type") or card.get("media_type") or "movie"
        media_type = "series" if raw_type in ("tv", "series") else "movie"
        card["poster"] = _poster_url(
            card.get("imdb_id") or "",
            card.get("poster") or "",
            card.get("tmdb_id"),
            media_type,
        )
        out.append(card)
    if settings.fanart_enabled:
        await asyncio.gather(*(
            _apply_fanart(card, {
                "imdb_id": card.get("imdb_id"),
                "tmdb_id": card.get("tmdb_id"),
                "media_type": "tv" if (card.get("type") or card.get("media_type")) in ("tv", "series") else "movie",
            })
            for card in out
        ))
    return out


async def _attach_hero_poster(data: dict) -> dict:
    """Resolve the title hero poster using the dashboard's announcement poster provider."""
    from Backend.helper.announcer import announcement_image_url
    from Backend.helper.poster_provider import _abs_media_url

    out = dict(data)
    info = {
        "imdb_id": out.get("imdb_id") or "",
        "tmdb_id": out.get("tmdb_id"),
        "media_type": out.get("type") or "movie",
        "poster": out.get("poster") or "",
        "backdrop": out.get("backdrop") or "",
    }
    fallbacks = {_abs_media_url(p) for p in (info["backdrop"], info["poster"]) if p}
    hero_url = ""
    try:
        hero_url = await announcement_image_url(info) or ""
    except Exception as exc:
        LOGGER.warning("[Library API] Announcement poster lookup failed: %s", exc)
    out["hero_poster"] = hero_url or info["backdrop"] or info["poster"]
    out["hero_poster_from_provider"] = bool(hero_url and hero_url not in fallbacks)
    return out


@router.get("/api/library/item/{key:path}")
async def public_library_item(key: str):
    """Fetch title details, seasons, episodes and available file metadata."""
    try:
        data = await get_library_item_details(key)
        if not data:
            raise HTTPException(status_code=404, detail="Media item not found.")
        from Backend.helper.search_bot_links import search_bot_link
        from Backend.helper.settings_manager import SettingsManager
        out = await _attach_hero_poster(data)
        out["get_file_url"] = search_bot_link(
            SettingsManager.current().search_bot_username, out.get("title"), out.get("release_year")
        )
        return out
    except HTTPException:
        raise
    except Exception as exc:
        LOGGER.exception("[Library API] Item request failed for %s", key)
        raise HTTPException(status_code=500, detail="Failed to fetch item details.") from exc


@router.get("/api/library/missing")
async def public_library_missing(
    type: str = Query("movie", pattern="^(movie|tv|series)$"),
    tmdb_id: int | None = Query(None),
    imdb_id: str = Query("", max_length=20),
):
    """Detail for a title that is not in the library: Nuvio link + release status."""
    try:
        data = await get_missing_details(type, tmdb_id, imdb_id)
        return await _attach_hero_poster(data)
    except Exception as exc:
        LOGGER.exception("[Library API] Missing-title request failed")
        raise HTTPException(status_code=500, detail="Failed to fetch title details.") from exc


@router.get("/api/library/badges")
async def public_library_badges(ids: str = Query("", max_length=600), movies: str = Query("", max_length=600)):
    """Poster tags for a page of cards: ?ids=<series tmdb ids>&movies=<movie tmdb ids>."""
    from Backend.helper.library_status import (
        get_movie_badges, get_ongoing_map, get_soon_map, get_upcoming_map, get_upcoming_series_map,
    )
    tv_ids = [int(x) for x in ids.split(",") if x.strip().isdigit()][:60]
    mv_ids = [int(x) for x in movies.split(",") if x.strip().isdigit()][:60]
    try:
        ongoing, upcoming, upcoming_tv, movie, soon_tv = await asyncio.gather(
            get_ongoing_map(tv_ids) if tv_ids else asyncio.sleep(0, result={}),
            get_upcoming_map(mv_ids) if mv_ids else asyncio.sleep(0, result={}),
            get_upcoming_series_map(tv_ids) if tv_ids else asyncio.sleep(0, result={}),
            get_movie_badges(mv_ids) if mv_ids else asyncio.sleep(0, result={}),
            get_soon_map("tv", tv_ids) if tv_ids else asyncio.sleep(0, result={}),
        )
        return {"ongoing": ongoing, "upcoming": upcoming, "upcoming_tv": upcoming_tv, "movie": movie,
                "soon_tv": soon_tv}
    except Exception:
        LOGGER.exception("[Library API] Badge request failed")
        return {"ongoing": {}, "upcoming": {}, "upcoming_tv": {}, "movie": {}, "soon_tv": {}}


@router.get("/api/library/credits")
async def public_library_credits(
    type: str = Query("movie", pattern="^(movie|tv|series)$"),
    tmdb_id: int | None = Query(None),
    imdb_id: str = Query("", max_length=20),
):
    """Cast, director and community reviews (Trakt when a key is set, TMDB otherwise)."""
    from Backend.helper.title_info import get_title_info
    try:
        return await get_title_info(type, tmdb_id, imdb_id)
    except Exception:
        LOGGER.exception("[Library API] Credits request failed")
        return {}


@router.get("/api/library/related/{key:path}")
async def public_library_related(key: str):
    """TMDB recommendations + franchise collection (sorted oldest-first) for a library item."""
    parts = key.split("-")
    if len(parts) < 3:
        raise HTTPException(status_code=404, detail="Invalid media key.")
    try:
        tmdb_id = int(parts[2])
    except ValueError:
        raise HTTPException(status_code=404, detail="Invalid media key.")
    try:
        res = await get_related(parts[0], tmdb_id)
        if isinstance(res, dict):
            res = dict(res)
            if res.get("similar"):
                res["similar"] = await _apply_listing_posters(res["similar"])
            if isinstance(res.get("collection"), dict) and res["collection"].get("parts"):
                col = dict(res["collection"])
                col["parts"] = await _apply_listing_posters(col["parts"])
                res["collection"] = col
        return res
    except Exception as exc:
        LOGGER.exception("[Library API] Related request failed for %s", key)
        raise HTTPException(status_code=500, detail="Failed to fetch related titles.") from exc
