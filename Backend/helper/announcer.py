import asyncio
import re
from io import BytesIO
from datetime import datetime
from html import escape

import httpx
from asyncio import create_task

from pyrogram.enums import ParseMode
from pyrogram.errors import FloodWait, MessageDeleteForbidden, MessageIdInvalid
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from Backend.helper.poster_provider import _poster_url
from Backend.helper.low_quality import release_flags
from Backend import db
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER
from Backend.pyrofork.bot import StreamBot, get_streambot_url


#----- Accept either a numeric channel id (-100...) or an @username
def _resolve_chat(value: str):
    value = str(value or "").strip()
    if not value:
        return None
    try:
        return int(value)
    except ValueError:
        return value


#----- Atomically claim a title so it is announced at most once; returns True if newly claimed
async def _claim(media_type: str, tmdb_id) -> bool:
    if not tmdb_id:
        return False
    result = await db.dbs["tracking"]["announced"].update_one(
        {"_id": f"{media_type}:{tmdb_id}"},
        {"$setOnInsert": {"at": datetime.utcnow()}},
        upsert=True,
    )
    return result.upserted_id is not None


async def _store_announcement_msg(media_type: str, tmdb_id, chat_id, message_id: int) -> None:
    if not tmdb_id or not message_id:
        return
    try:
        await db.dbs["tracking"]["announced"].update_one(
            {"_id": f"{media_type}:{tmdb_id}"},
            {"$set": {"chat_id": chat_id, "message_id": message_id, "at": datetime.utcnow()}},
            upsert=True,
        )
    except Exception as e:
        LOGGER.warning(f"Failed to store announcement message id: {e}")


MAX_BYTES = 8 * 1024 * 1024


async def announcement_photo(url: str) -> BytesIO:
    async with httpx.AsyncClient(follow_redirects=True, timeout=15.0) as client:
        response = await client.get(url)
        response.raise_for_status()
    photo = BytesIO(response.content)
    photo.name = "poster.jpg"
    return photo


def _is_cam_print(info: dict) -> bool:
    if info.get("theatrical_release"):
        return True
    files = [item for item in (info.get("telegram") or []) if item]
    title = str(info.get("title") or "")
    if files:
        return all(release_flags(item, title)[0] for item in files)
    return bool(release_flags(info.get("file_name") or info.get("name") or "", title)[0])


def _build_caption(info: dict) -> str:
    is_tv = info.get("media_type") == "tv"
    raw_title = str(info.get("title") or "Unknown").strip()
    year = str(info.get("year") or "").strip()
    display_label = raw_title
    if year and not re.search(r"(?<!\d)" + re.escape(year) + r"(?!\d)", raw_title):
        display_label += f" ({year})"
    header = f"{'📺' if is_tv else '🎬'} <b><code>{escape(display_label)}</code></b>"

    lines = [header, "", f"🗂 <b>Type:</b> {'Series' if is_tv else 'Movie'}"]
    if is_tv:
        seasons = info.get("season_numbers")
        if not seasons and info.get("season_number") is not None:
            seasons = [info.get("season_number")]
        normalized = []
        for value in seasons or []:
            try:
                number = int(value)
                if number >= 0 and number not in normalized:
                    normalized.append(number)
            except (TypeError, ValueError):
                continue
        if normalized:
            normalized.sort()
            label = ", ".join("Specials" if number == 0 else f"Season {number}" for number in normalized)
            lines.append(f"📀 <b>Season:</b> {escape(label)}")
    if info.get("rate"):
        try:
            lines.append(f"⭐ <b>Rating:</b> {round(float(info['rate']), 1)}")
        except (TypeError, ValueError):
            pass
    genres = info.get("genres") or []
    if genres:
        lines.append(f"🎭 <b>Genres:</b> {escape(', '.join(str(genre) for genre in genres[:4]))}")

    description = (info.get("description") or "").strip()
    if description:
        if len(description) > 320:
            description = description[:317].rstrip() + "..."
        lines += ["", f"<i>{escape(description)}</i>"]
    if info.get("torrent_source_id") or info.get("torrent_source"):
        lines += ["", "(Torrent)"]
    if _is_cam_print(info):
        lines += ["", "<i>⚠️ Cam print</i>"]
    return "\n".join(lines)


def _build_markup(info: dict, include_addon: bool = True):
    rows = []
    playback_buttons = []
    is_torrent = bool(info.get("torrent_source_id") or info.get("torrent_source"))
    base = SettingsManager.current().base_url
    imdb_id = str(info.get("imdb_id") or "").strip()
    stremio_type = "series" if info.get("media_type") == "tv" else "movie"
    if base and imdb_id:
        playback_buttons.append(
            InlineKeyboardButton("📱 Nuvio", url=f"{base}/open/nuvio/{stremio_type}/{imdb_id}")
        )
    if not is_torrent:
        from Backend.helper.search_bot_links import search_bot_link
        search_url = search_bot_link(
            SettingsManager.current().search_bot_username, info.get("title"), info.get("year")
        )
        if search_url:
            playback_buttons.append(InlineKeyboardButton("📁 Get File", url=search_url))
    if playback_buttons:
        rows.append(playback_buttons)

    info_row = []
    bot_url = get_streambot_url()
    if include_addon and bot_url and bot_url != "https://t.me/":
        info_row.append(InlineKeyboardButton("🤖 Get Addon", url=bot_url))
    tmdb_id = info.get("tmdb_id")
    if base and tmdb_id:
        title_type = "tv" if info.get("media_type") == "tv" else "movie"
        info_row.append(InlineKeyboardButton("ℹ️ More Info", url=f"{base}/title/{title_type}/{tmdb_id}"))
    if info_row:
        rows.append(info_row)
    return InlineKeyboardMarkup(rows) if rows else None


async def announcement_image_url(info: dict, audience: str = "announcement") -> str:
    settings = SettingsManager.current()
    fallback = info.get("backdrop") or info.get("poster")
    provider = settings.announcement_poster_provider
    if provider == "listing":
        # Follow the configured stream/listing provider priority, including Fanart
        # when it is the only enabled artwork source.
        provider = None
        if (settings.fanart_enabled and not settings.pictorium_poster_enabled
                and not settings.posterplus_poster_enabled and not settings.spatial_poster_enabled
                and not settings.better_poster_enabled and not settings.rpdb_enabled):
            provider = "fanart"
    elif provider == "fanart":
        from Backend.helper.fanart import fanart_artwork
        try:
            art = await fanart_artwork(info.get("imdb_id"), info.get("tmdb_id"), info.get("media_type"))
            return art.get("poster") or art.get("background") or fallback or ""
        except Exception as exc:
            LOGGER.warning(f"Announcement Fanart lookup failed: {exc}")
            return fallback or ""
    return _poster_url(info.get("imdb_id"), fallback, tmdb_id=info.get("tmdb_id"),
                       media_type=info.get("media_type", "movie"), provider=provider)


async def _announce(info: dict) -> None:
    settings = SettingsManager.current()
    chat = _resolve_chat(settings.announcement_channel)
    if not settings.announce_new_content or chat is None:
        return
    if not await _claim(info.get("media_type"), info.get("tmdb_id")):
        return

    caption = _build_caption(info)
    poster = await announcement_image_url(info)
    markup = _build_markup(info)

    try:
        sent = None
        if poster:
            try:
                sent = await StreamBot.send_photo(chat, poster, caption=caption,
                                           parse_mode=ParseMode.HTML, reply_markup=markup)
            except FloodWait:
                raise
            except Exception:
                sent = None
        if sent is None:
            sent = await StreamBot.send_message(chat, caption, parse_mode=ParseMode.HTML,
                                     reply_markup=markup, disable_web_page_preview=True)
        if sent is not None:
            await _store_announcement_msg(info.get("media_type"), info.get("tmdb_id"), chat, sent.id)
    except FloodWait as e:
        LOGGER.warning(f"Announcement FloodWait for {e.value}s")
    except Exception as e:
        LOGGER.error(f"Announcement failed for '{info.get('title')}': {e}")


_ANNOUNCE_QUEUE_MAX = 5000
_announce_queue: asyncio.Queue | None = None
_announce_worker: asyncio.Task | None = None


async def _announce_worker_loop() -> None:
    while True:
        info = await _announce_queue.get()
        try:
            await _announce(info)
        except Exception as exc:
            LOGGER.error("Announcement worker error: %s: %s", type(exc).__name__, exc)
        finally:
            _announce_queue.task_done()


def announce_new_media(info: dict) -> None:
    global _announce_queue, _announce_worker
    try:
        loop = asyncio.get_running_loop()
        if _announce_queue is None:
            _announce_queue = asyncio.Queue(maxsize=_ANNOUNCE_QUEUE_MAX)
        if _announce_worker is None or _announce_worker.done():
            _announce_worker = loop.create_task(_announce_worker_loop())
        _announce_queue.put_nowait(dict(info))
    except asyncio.QueueFull:
        LOGGER.warning("Announcement queue is full; skipping an announcement.")
    except RuntimeError:
        LOGGER.warning("Announcement skipped: no running event loop.")


#----- Delete the announcement message when media is removed from the library
async def delete_announcement(media_type: str, tmdb_id) -> None:
    if not tmdb_id:
        return
    key = f"{media_type}:{tmdb_id}"
    try:
        doc = await db.dbs["tracking"]["announced"].find_one_and_delete({"_id": key})
    except Exception as e:
        LOGGER.warning(f"Failed to lookup announcement for {key}: {e}")
        return
    if not doc:
        return
    chat_id = doc.get("chat_id")
    message_id = doc.get("message_id")
    if not chat_id or not message_id:
        return
    try:
        await StreamBot.delete_messages(chat_id, message_id)
        LOGGER.info(f"Deleted announcement message {message_id} for {key}")
    except (MessageDeleteForbidden, MessageIdInvalid) as e:
        LOGGER.warning(f"Could not delete announcement {message_id} for {key}: {e}")
    except FloodWait as e:
        LOGGER.warning(f"FloodWait deleting announcement for {key}: {e.value}s")
    except Exception as e:
        LOGGER.warning(f"Failed to delete announcement message for {key}: {e}")


def delete_announcement_async(media_type: str, tmdb_id) -> None:
    try:
        create_task(delete_announcement(media_type, tmdb_id))
    except RuntimeError:
        LOGGER.warning("Announcement delete skipped: no running event loop.")
