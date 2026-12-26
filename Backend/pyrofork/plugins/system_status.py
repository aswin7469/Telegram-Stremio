from pyrogram import Client, enums, filters

from Backend import db
from Backend.config import Telegram
from Backend.helper.stats_display import collect_stats, format_stats
from Backend.logger import LOGGER


@Client.on_message(filters.command("stats") & filters.private)
async def stats_command(client, message):
    user_id = message.from_user.id if message.from_user else None
    is_owner = user_id == Telegram.OWNER_ID
    if not is_owner and not (user_id and await db.get_api_token_by_user(user_id)):
        return await message.reply_text("This command is available to registered addon users only.")
    try:
        text = format_stats(await collect_stats(db, refresh=is_owner))
    except Exception:
        LOGGER.exception("Could not load stats")
        text = "⚠️ Could not load system stats. Please try again shortly."
    await message.reply_text(text, parse_mode=enums.ParseMode.DISABLED)
