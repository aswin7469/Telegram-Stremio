from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from Backend.config import Telegram
from Backend.helper import review_actions
from Backend.logger import LOGGER

_busy: set = set()


#----- Replace one title's buttons, leaving the other rows of a batched notice
async def _set_row(query, key: str, buttons: list) -> None:
    rows = []
    for row in query.message.reply_markup.inline_keyboard:
        data = str(getattr(row[0], "callback_data", "") or "")
        rows.append(buttons if data.endswith(f":{key}") else row)
    await query.message.edit_reply_markup(InlineKeyboardMarkup(rows))


@Client.on_callback_query(filters.regex(r"^mrv:(ok|no|yes|back|done):([mt]):(\d+):(-?\d+)$"))
async def review_action(client, query):
    if query.from_user.id != Telegram.OWNER_ID:
        return await query.answer("Only the owner can review titles.", show_alert=True)
    action, kind, db_index, tmdb_id = query.matches[0].groups()
    key = f"{kind}:{db_index}:{tmdb_id}"
    if action == "done":
        return await query.answer("Already handled.")

    label = query.message.reply_markup.inline_keyboard
    number = ""
    for row in label:
        if str(row[0].callback_data or "").endswith(f":{key}"):
            number = "".join(ch for ch in row[0].text if ch.isdigit())[:2]
    number = f" {number}" if number else ""

    #----- Decline removes files, so it asks once more
    if action == "no":
        await query.answer("Tap confirm to move it to Skipped.")
        return await _set_row(query, key, [
            InlineKeyboardButton(f"⚠️ Confirm decline{number}", callback_data=f"mrv:yes:{key}"),
            InlineKeyboardButton("↩️ Back", callback_data=f"mrv:back:{key}"),
        ])
    if action == "back":
        await query.answer()
        return await _set_row(query, key, [
            InlineKeyboardButton(f"✅ Approve{number}", callback_data=f"mrv:ok:{key}"),
            InlineKeyboardButton(f"❌ Decline{number}", callback_data=f"mrv:no:{key}"),
        ])

    if key in _busy:
        return await query.answer("Still working on it…")
    _busy.add(key)
    try:
        await query.answer("Working…")
        media_type = "tv" if kind == "t" else "movie"
        if action == "ok":
            result = await review_actions.approve(media_type, int(tmdb_id), int(db_index))
        else:
            result = await review_actions.decline(client, media_type, int(tmdb_id), int(db_index))
        #----- A partial failure keeps the buttons so it can be retried
        if not result.startswith("⚠️"):
            await _set_row(query, key, [InlineKeyboardButton(
                f"{result}{number and ' · #' + number.strip()}", callback_data=f"mrv:done:{key}")])
        else:
            await client.send_message(query.message.chat.id, result)
    except Exception as e:
        LOGGER.error(f"[REVIEW] button '{action}' failed for {key}: {e}")
        await client.send_message(query.message.chat.id, "⚠️ That action failed. Use the dashboard.")
    finally:
        _busy.discard(key)
