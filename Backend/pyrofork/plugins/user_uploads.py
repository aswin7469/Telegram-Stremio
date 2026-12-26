"""Videos sent to the bot in private: copy to the first AUTH channel and index them."""
import asyncio
from html import escape
from pathlib import Path
from re import escape as regex_escape

from pyrogram import Client, enums, filters
from pyrogram.errors import FloodWait

from Backend import db
from Backend.config import Telegram
from Backend.helper.announcer import _build_caption, _build_markup, announcement_image_url
from Backend.helper.metadata import extract_default_id
from Backend.helper.settings_manager import SettingsManager
from Backend.helper.task_manager import delete_message
from Backend.logger import LOGGER
from Backend.pyrofork.plugins.receiver import _is_supported_media, reingest_message

HTML = enums.ParseMode.HTML


async def _allowed(user_id: int) -> bool:
    settings = SettingsManager.current()
    if user_id == Telegram.OWNER_ID:
        return True
    return bool(settings.subscription and db.is_subscription_active(await db.get_user(user_id)))


async def _existing_title(filename: str):
    query = {"$regex": "^" + regex_escape(filename) + "$", "$options": "i"}
    for key, storage in db.dbs.items():
        if not key.startswith("storage_"):
            continue
        for collection, field in (("movie", "telegram.name"), ("tv", "seasons.episodes.telegram.name")):
            if doc := await storage[collection].find_one({field: query}):
                return doc.get("title") or filename
    return None


async def _send_card(message, info: dict, file_name: str) -> None:
    info = {**info, "file_name": file_name}
    caption = "✅ <b>Added to the library</b>\n\n" + _build_caption(info)
    try:
        url = await announcement_image_url(info)
        if url:
            await message.reply_photo(url, caption=caption, parse_mode=HTML,
                                      reply_markup=_build_markup(info), quote=True)
            return
    except Exception as exc:
        LOGGER.warning(f"Upload card poster failed: {exc}")
    await message.reply_text(caption, parse_mode=HTML, reply_markup=_build_markup(info), quote=True)


async def _ingest(client, message, override_id: str | None = None) -> None:
    settings = SettingsManager.current()
    media = message.video or message.document
    filename = Path(getattr(media, "file_name", None) or message.caption or "video").name
    if not settings.auth_channels:
        await message.reply_text("⚠️ <b>Ingestion is not configured</b>\n\nPlease contact the administrator.",
                                 parse_mode=HTML, quote=True)
        return
    if getattr(media, "file_name", None) and (title := await _existing_title(filename)):
        await message.reply_text(
            f"⚠️ <b>File already exists</b>\n\n<code>{escape(filename)}</code>\nis on <b>{escape(str(title))}</b>.",
            parse_mode=HTML, quote=True)
        return

    progress = await message.reply_text("⏳ <b>Processing your media…</b>\nChecking metadata and duplicates.",
                                        parse_mode=HTML, quote=True)
    channel = int(settings.auth_channels[0])
    copied, keep = None, False
    try:
        copied = await message.copy(channel)
        out = {"status": {"no_tag_filter": True}}
        result = await reingest_message(client, copied, override_id, out=out)
        if not result.get("ok"):
            reason = result.get("reason") or {}
            detail = " · ".join(str(v) for v in (reason.get("code"), reason.get("detail")) if v) or "No match found"
            await message.reply_text(
                f"⏭️ <b>Media not added</b>\n\n🧾 <b>Reason:</b> <code>{escape(detail[:300])}</code>\n\n"
                "Reply to your file with <code>/imdb &lt;IMDb link&gt;</code> to set the title yourself.",
                parse_mode=HTML, quote=True)
        elif out["status"].get("duplicate_skipped"):
            await message.reply_text("⚠️ <b>File already exists</b> in the library.", parse_mode=HTML, quote=True)
        else:
            keep = True
            await _send_card(message, out["metadata"], filename)
    except FloodWait as exc:
        await message.reply_text(f"⏳ Telegram rate limit. Please retry in {int(exc.value)} seconds.", quote=True)
    except Exception as exc:
        LOGGER.error(f"User upload failed: {exc}")
        await message.reply_text("⚠️ <b>Media processing couldn't be completed</b>\nPlease retry later.",
                                 parse_mode=HTML, quote=True)
    finally:
        if copied is not None and not keep:
            asyncio.create_task(delete_message(channel, copied.id))
        try:
            await progress.delete()
        except Exception:
            pass


@Client.on_message(filters.private & filters.incoming & (filters.video | filters.document), group=3)
async def user_upload(client, message):
    if not SettingsManager.current().allow_user_uploads or not message.from_user:
        return
    if not await _allowed(message.from_user.id):
        return
    if not _is_supported_media(message):
        await message.reply_text("🚫 <b>Unsupported media</b>\nPlease send a video file.", parse_mode=HTML, quote=True)
        return
    await _ingest(client, message)


@Client.on_message(filters.private & filters.command("imdb"), group=3)
async def upload_with_id(client, message):
    if not message.from_user or not await _allowed(message.from_user.id):
        return
    if not SettingsManager.current().allow_user_uploads:
        await message.reply_text("User uploads are currently disabled.")
        return
    target = message.reply_to_message
    if target and not (target.video or target.document) and target.reply_to_message_id:
        target = await client.get_messages(target.chat.id, target.reply_to_message_id)
    imdb_id = extract_default_id(" ".join(message.command[1:]))
    if not imdb_id or not target or not (target.video or target.document) or not _is_supported_media(target):
        await message.reply_text("Reply to your video with <code>/imdb &lt;IMDb link&gt;</code>.", parse_mode=HTML)
        return
    await _ingest(client, target, override_id=imdb_id)
