from html import escape

from pyrogram import Client, enums, filters

from Backend.config import Telegram
from Backend.helper.requests_manager import notify_requester, set_status
from Backend.helper.settings_manager import SettingsManager


@Client.on_callback_query(filters.regex(r"^sreq:(done|decline):([a-fA-F0-9]{24})$"))
async def request_action(client, query):
    admins = {Telegram.OWNER_ID, *SettingsManager.current().approver_ids}
    if query.from_user.id not in admins:
        return await query.answer("You are not authorized to manage requests.", show_alert=True)
    action, request_id = query.matches[0].group(1), query.matches[0].group(2)
    status = "uploaded" if action == "done" else "denied"
    doc = await set_status(request_id, status, only_pending=True)
    if not doc:
        return await query.answer("This request was already processed.", show_alert=True)
    await query.answer("Request completed." if action == "done" else "Request declined.")
    label = "✅ Done" if action == "done" else "❌ Declined"
    await query.message.edit_text(
        f"{query.message.text.html}\n\n{label} by {escape(query.from_user.first_name or 'admin')}",
        parse_mode=enums.ParseMode.HTML,
    )
    await notify_requester(client, doc, status)
