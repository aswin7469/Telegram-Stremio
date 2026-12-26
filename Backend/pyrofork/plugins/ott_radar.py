import asyncio
import time
from html import escape

from pyrogram import Client, enums, filters
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from Backend import db
from Backend.helper.ott_radar import (
    add_watch, get_week_releases, list_watchlist, remove_watch,
    search_titles, send_title_card, _indexed_doc, _short_date,
)
from Backend.logger import LOGGER


def _ott_menu_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Released This week", callback_data="ott:released")],
        [InlineKeyboardButton("🗓 Upcoming Releases", callback_data="ott:upcoming")],
    ])


PAGE_SIZE = 10
_RELEASE_TTL = 600
_RELEASE_CACHE: dict = {}
_FETCH_LOCKS: dict = {}

_TITLES = {
    "released": "✅ <b>Released This week</b>",
    "upcoming": "🗓 <b>Upcoming OTT Releases</b>",
}


def _menu_only_markup():
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ OTT menu", callback_data="ott:menu")]])


def _sort_releases(items, upcoming):
    """Sort by release date (released: newest first, upcoming: soonest first); ties by title."""
    def title_key(item):
        doc = item.get("doc") or {}
        return (doc.get("title") or doc.get("name") or "").lower()
    items = sorted(items, key=title_key)
    return sorted(items, key=lambda item: item.get("date") or "", reverse=not upcoming)


def _cached_releases(kind):
    entry = _RELEASE_CACHE.get(kind)
    if entry and time.monotonic() - entry[0] < _RELEASE_TTL:
        return entry[1]
    return None


async def _load_releases(kind):
    cached = _cached_releases(kind)
    if cached is not None:
        return cached
    lock = _FETCH_LOCKS.setdefault(kind, asyncio.Lock())
    async with lock:
        cached = _cached_releases(kind)  # another user may have just fetched it
        if cached is not None:
            return cached
        upcoming = kind == "upcoming"
        items = _sort_releases(await get_week_releases(upcoming=upcoming), upcoming)
        if items:  # don't cache empty results, they may be a TMDB hiccup
            _RELEASE_CACHE[kind] = (time.monotonic(), items)
        return items


def _release_keyboard(items, kind, page):
    pages = max(1, -(-len(items) // PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    rows = []
    for item in items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
        doc = item["doc"]
        title = doc.get("title") or doc.get("name") or "Unknown"
        media = item["media_type"]
        episode = ""
        if media != "movie" and item.get("season_number") is not None and item.get("episode_number") is not None:
            episode = f" · S{int(item['season_number']):02d}E{int(item['episode_number']):02d}"
        suffix = f"{episode} · {_short_date(item['date'])}"
        prefix = '🎬' if media == 'movie' else '📺'
        max_title = max(8, 60 - len(prefix) - len(suffix) - 2)
        short_title = title if len(title) <= max_title else title[:max_title - 1].rstrip() + "…"
        label = f"{prefix} {short_title} {suffix}"
        rows.append([InlineKeyboardButton(
            label,
            callback_data=f"ott:card:{media}:{int(doc['tmdb_id'])}:{int(doc.get('db_index') or 1)}",
        )])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"ott:page:{kind}:{page - 1}"))
        nav.append(InlineKeyboardButton(f"{page + 1}/{pages}", callback_data="ott:noop"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"ott:page:{kind}:{page + 1}"))
        rows.append(nav)
    rows.append([InlineKeyboardButton("⬅️ OTT menu", callback_data="ott:menu")])
    return InlineKeyboardMarkup(rows)


def _release_text(kind, total, page):
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    order = "newest first" if kind == "released" else "soonest first · next 14 days"
    return (
        f"{_TITLES[kind]}\n"
        f"<i>{total} titles · {order} · Page {page + 1}/{pages}</i>\n"
        "<i>Tap a title to open its announcement-style card.</i>"
    )


async def _safe_edit(message, text, reply_markup=None):
    try:
        await message.edit_text(
            text, parse_mode=enums.ParseMode.HTML,
            reply_markup=reply_markup, disable_web_page_preview=True,
        )
    except Exception as exc:
        if "MESSAGE_NOT_MODIFIED" not in str(exc).upper().replace(" ", "_"):
            raise


async def _show_releases(message, kind, page):
    if _cached_releases(kind) is None:
        await _safe_edit(
            message,
            f"{_TITLES[kind]}\n\n⏳ <i>Fetching releases from TMDB and your library… this can take a few seconds.</i>",
        )
    items = await _load_releases(kind)
    if not items:
        empty = (
            "No matching OTT releases were found this week."
            if kind == "released" else
            "No matching releases were found for the next 14 days."
        )
        return await _safe_edit(message, f"{_TITLES[kind]}\n\n{empty}", _menu_only_markup())
    await _safe_edit(message, _release_text(kind, len(items), page), _release_keyboard(items, kind, page))


def _watchlist_markup(items):
    rows = []
    for item in items:
        title = item.get("title") or "Title"
        kind = item.get("media_type") or "movie"
        mid = int(item.get("tmdb_id") or 0)
        label = f"❌ {title}"
        if len(label) > 60:
            label = label[:57] + "..."
        rows.append([InlineKeyboardButton(
            label, callback_data=f"ott:remove:{kind}:{mid}",
        )])
    return InlineKeyboardMarkup(rows) if rows else None


@Client.on_message(filters.command("ott"), group=1)
async def ott_command(client: Client, message: Message):
    text = (
        "📡 <b>Caitlin OTT Radar</b>\n\n"
        "Track Hollywood (English), Indian (Hindi, Malayalam, Tamil, Telugu and more) and Korean (K-drama) OTT releases using TMDB and Trakt. A title counts as released as soon as it is on OTT in any country, dated by its earliest release. Release discovery includes titles whether or not they are indexed in Caitlin.\n\n"
        "✅ <b>Released This week</b> — browse all this week's OTT movie releases and newly aired series episodes. "
        "Tap a title to open its announcement-style poster, details and playback/file buttons.\n\n"
        "🗓 <b>Upcoming Releases</b> — see the date and title of indexed movies and series episodes scheduled "
        "for the next 14 days, whether indexed or not.\n\n"
        "Use <code>/notify title name</code> to get a private alert when a title's OTT date is announced "
        "or it becomes available."
    )
    await message.reply_text(
        text, parse_mode=enums.ParseMode.HTML, reply_markup=_ott_menu_keyboard(),
        disable_web_page_preview=True,
    )


@Client.on_message(filters.private & filters.command("notify"), group=1)
async def notify_command(client: Client, message: Message):
    if not message.from_user:
        return
    query = " ".join((message.command or [])[1:]).strip()
    if not query:
        items = await list_watchlist(message.from_user.id)
        if not items:
            return await message.reply_text(
                "🔔 <b>OTT notifications</b>\n\n"
                "Use <code>/notify movie or series name</code> to follow a title. "
                "I'll send you a private alert when an OTT date is announced or it releases.",
                parse_mode=enums.ParseMode.HTML,
            )
        lines = ["🔔 <b>Your OTT notification watchlist</b>", ""]
        for item in items:
            date = _short_date(item.get("announced_date") or "") if item.get("announced_date") else "date not announced"
            lines.append(f"• {_escape_text(item.get('title'))} — <i>{escape(date)}</i>")
        return await message.reply_text(
            "\n".join(lines), parse_mode=enums.ParseMode.HTML,
            reply_markup=_watchlist_markup(items),
        )

    status = await message.reply_text("🔎 <i>Searching TMDB...</i>", parse_mode=enums.ParseMode.HTML)
    try:
        results = await search_titles(query)
        if not results:
            return await status.edit_text(
                f"😕 No movie or series found for <b>{escape(query)}</b>.",
                parse_mode=enums.ParseMode.HTML,
            )
        if len(results) == 1:
            result = results[0]
            response = await add_watch(message.from_user.id, result["media_type"], result["tmdb_id"])
            return await status.edit_text(response, parse_mode=enums.ParseMode.HTML)
        rows = []
        for item in results[:8]:
            year = (item.get("date") or "")[:4]
            label = f"{'🎬' if item['media_type'] == 'movie' else '📺'} {item['title']}"
            if year:
                label += f" ({year})"
            if len(label) > 60:
                label = label[:57] + "..."
            rows.append([InlineKeyboardButton(
                label,
                callback_data=f"ott:watchpick:{item['media_type']}:{item['tmdb_id']}",
            )])
        await status.edit_text(
            f"🔔 <b>Choose the title to follow</b>\n\nResults for <i>{escape(query)}</i>:",
            parse_mode=enums.ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )
    except Exception as exc:
        LOGGER.warning(f"[OTT Radar] /notify search failed: {exc}")
        await status.edit_text("Unable to search right now. Please try again later.")


def _escape_text(value):
    return escape(str(value or ""))


@Client.on_callback_query(filters.regex(r"^ott:"))
async def ott_callback(client: Client, query):
    if not query.from_user or not query.message:
        return await query.answer("This button is unavailable.", show_alert=True)
    parts = (query.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""

    try:
        if action == "menu":
            await query.message.edit_text(
                "📡 <b>Caitlin OTT Radar</b>\n\n"
                "Browse this week's indexed OTT releases or the upcoming 14-day schedule. "
                "Use <code>/notify title name</code> for private release alerts.",
                parse_mode=enums.ParseMode.HTML,
                reply_markup=_ott_menu_keyboard(),
            )
            return await query.answer()

        if action == "noop":
            return await query.answer()

        if action in ("released", "upcoming", "page"):
            if action == "page":
                if len(parts) < 4 or parts[2] not in _TITLES:
                    return await query.answer()
                kind, page = parts[2], int(parts[3])
            else:
                kind, page = action, 0
            await query.answer()  # answer immediately; the fetch below can take a while
            if action != "page" and _cached_releases(kind) is not None:
                # Pressing the menu button always shows the fetching message (uncached loads show it in _show_releases).
                await _safe_edit(
                    query.message,
                    f"{_TITLES[kind]}\n\n⏳ <i>Fetching releases from TMDB and your library… this can take a few seconds.</i>",
                )
            await _show_releases(query.message, kind, page)
            return

        if action == "card" and len(parts) >= 5:
            kind, tmdb_id, db_index = parts[2], int(parts[3]), int(parts[4])
            doc = await _indexed_doc(kind, tmdb_id)
            if not doc:
                from Backend.helper.ott_radar import tmdb as _tmdb, _tmdb_doc
                detail = await _tmdb(f"/{'tv' if kind in ('tv', 'series') else 'movie'}/{tmdb_id}")
                doc = _tmdb_doc(detail, "tv" if kind in ("tv", "series") else "movie", tmdb_id)
            if not doc:
                return await query.answer("This title is no longer available from TMDB.", show_alert=True)
            await query.answer("Opening title card...")
            await send_title_card(client, query.message.chat.id, doc)
            return

        if action == "watchpick" and len(parts) >= 4:
            kind, tmdb_id = parts[2], int(parts[3])
            response = await add_watch(query.from_user.id, kind, tmdb_id)
            await query.answer("Notification preference updated.", show_alert=True)
            return await query.message.reply_text(response, parse_mode=enums.ParseMode.HTML)

        if action == "remove" and len(parts) >= 4:
            kind, tmdb_id = parts[2], int(parts[3])
            await remove_watch(query.from_user.id, kind, tmdb_id)
            items = await list_watchlist(query.from_user.id)
            if not items:
                await query.message.edit_text(
                    "📭 <b>Your OTT notification watchlist is empty.</b>\n"
                    "Use <code>/notify title name</code> to follow a title.",
                    parse_mode=enums.ParseMode.HTML,
                )
            else:
                lines = ["🔔 <b>Your OTT notification watchlist</b>", ""]
                for item in items:
                    when = _short_date(item.get("announced_date") or "") if item.get("announced_date") else "date not announced"
                    lines.append(f"• {_escape_text(item.get('title'))} — <i>{escape(when)}</i>")
                await query.message.edit_text(
                    "\n".join(lines), parse_mode=enums.ParseMode.HTML,
                    reply_markup=_watchlist_markup(items),
                )
            return await query.answer("Removed from watchlist.")

    except Exception as exc:
        LOGGER.warning(f"[OTT Radar] Callback {query.data!r} failed: {exc}")
        return await query.answer("Something went wrong. Please try again.", show_alert=True)
    await query.answer()


@Client.on_message(filters.private & filters.command("watchlist"), group=1)
async def watchlist_alias(client: Client, message: Message):
    items = await list_watchlist(message.from_user.id) if message.from_user else []
    if not items:
        return await message.reply_text(
            "📭 <b>Your OTT notification watchlist is empty.</b>\n"
            "Use <code>/notify title name</code> to follow a title.",
            parse_mode=enums.ParseMode.HTML,
        )
    lines = ["🔔 <b>Your OTT notification watchlist</b>", ""]
    for item in items:
        when = _short_date(item.get("announced_date") or "") if item.get("announced_date") else "date not announced"
        lines.append(f"• {_escape_text(item.get('title'))} — <i>{escape(when)}</i>")
    await message.reply_text(
        "\n".join(lines), parse_mode=enums.ParseMode.HTML,
        reply_markup=_watchlist_markup(items),
    )
