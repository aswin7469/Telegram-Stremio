from datetime import datetime
from html import escape

from pyrogram import Client, enums, filters
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from Backend import db
from Backend.config import Telegram
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER
from Backend.helper.subscriber_tools import (
    subscriber_action_keyboard, addons_keyboard, collections_keyboard,
    subscriber_overview_text, subscriber_help_text,
)

def _currency_symbol(code):
    return {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "AUD": "A$", "CAD": "C$", "SGD": "S$", "AED": "د.إ", "BRL": "R$"}.get((code or "INR").upper(), f"{(code or 'INR')} ")





@Client.on_message(filters.command("help") & filters.private, group=10)
async def subscriber_help_command(client: Client, message: Message):
    if not message.from_user:
        return
    await message.reply_text(
        await subscriber_help_text(message.from_user.id),
        quote=True,
        parse_mode=enums.ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="subscriber:home")]]),
    )


@Client.on_callback_query(filters.regex(r"^subscriber:help$"))
async def subscriber_help_callback(client: Client, query):
    if not query.from_user or not query.message or query.message.chat.id != query.from_user.id:
        return await query.answer("Open this help from your private bot chat.", show_alert=True)
    await query.message.edit_text(
        text=await subscriber_help_text(query.from_user.id),
        parse_mode=enums.ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="subscriber:home")]]),
    )
    await query.answer()


async def _edit_subscriber_screen(query, text, keyboard):
    await query.message.edit_text(text, parse_mode=enums.ParseMode.HTML, reply_markup=keyboard)


@Client.on_callback_query(filters.regex(r"^subscriber:(addons|telegram|collections|home)$"))
async def subscriber_navigation(client: Client, query):
    if not query.from_user or not query.message or query.message.chat.id != query.from_user.id:
        return await query.answer("Open this menu in your private bot chat.", show_alert=True)
    action = query.matches[0].group(1)
    token_doc = await db.get_api_token_by_user(query.from_user.id)
    token = token_doc.get("token") if token_doc else None
    if action in {"addons", "telegram"}:
        text = (
            "📲 <b>Addons</b>\n\n"
            "Install your Telegram addon to enable the CaitlinStream experience.\n\n"
            "1️⃣ Copy the Telegram addon and install it in your app.\n"
            "2️⃣ Open your app → Addons → Add addon by URL and paste the manifest.\n\n"
            "Use Configure to customize the Telegram addon before installing."
        )
        await _edit_subscriber_screen(query, text, addons_keyboard(token))
    elif action == "collections":
        text = (
            "🗂 <b>Collections</b>\n\n"
            "Choose the collection groups you want to add. You can select multiple groups or choose All.\n"
            "1. Make sure you have installed your Telegram addon.\n"
            "2. Select one or more categories, or tap All.\n"
            "3. Tap Generate, then tap the single <b>Open link</b> button.\n"
            "4. On the page that opens, tap <b>Copy JSON</b> to copy all selected collections together.\n"
            "5. In Nuvio, open Settings → Layout → Collections → tap the clipboard icon and paste the contents."
        )
        await _edit_subscriber_screen(query, text, collections_keyboard())
    else:
        await _edit_subscriber_screen(
            query,
            subscriber_overview_text(token),
            subscriber_action_keyboard(token),
        )
    await query.answer()


@Client.on_callback_query(filters.regex(r"^collections:(toggle|all|generate):"))
async def collection_selection(client: Client, query):
    if not query.from_user or not query.message or query.message.chat.id != query.from_user.id:
        return await query.answer("Open Collections in your private bot chat.", show_alert=True)
    parts = query.data.split(":")
    action = parts[1]
    if action == "toggle":
        key, mask = parts[2], parts[3]
        index = {"streaming": 0, "genres": 1, "regional": 2, "franchise": 3}.get(key)
        mask = (mask + "0000")[:4]
        if index is None or len(mask) != 4:
            return await query.answer("Invalid selection.", show_alert=True)
        bits = list(mask)
        bits[index] = "0" if bits[index] == "1" else "1"
        await query.message.edit_reply_markup(reply_markup=collections_keyboard("".join(bits)))
        await query.answer()
        return
    mask = (parts[2] + "0000")[:4]
    if action == "all":
        await query.message.edit_reply_markup(reply_markup=collections_keyboard(mask))
        return await query.answer("All collections selected." if mask == "1111" else "Selection cleared.")
    if not any(bit == "1" for bit in mask):
        return await query.answer("Select at least one collection.", show_alert=True)
    token_doc = await db.get_api_token_by_user(query.from_user.id)
    token = token_doc.get("token") if token_doc else ""
    if not token:
        return await query.answer("Your addon token is not ready. Send /start again or contact the administrator.", show_alert=True)
    base = SettingsManager.current().base_url.rstrip("/")
    if not base:
        return await query.answer("The server base URL is not configured.", show_alert=True)
    copy_url = f"{base}/stremio/{token}/collections-copy/{mask}"
    await query.message.edit_text(
        "✅ <b>Collections generated!</b>\n\n"
        "Your selected groups are combined into one JSON configuration. "
        "Open the link, then tap <b>Copy JSON</b> to copy all selected collections together. Paste the contents in Nuvio → Settings → Layout → Collections.",
        parse_mode=enums.ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔗 Open link", url=copy_url)],
            [InlineKeyboardButton("⬅️ Back to collections", callback_data="subscriber:collections")],
        ]),
    )
    await query.answer("Collections generated.")


#----- Request deep link from the website: only users with access can trigger a request
async def _handle_web_request(message: Message, payload: str) -> bool:
    """True when the request was handled; False falls through to the normal /start menu
    (which shows plans / access options to users without access)."""
    from Backend.helper.web_requests import parse_payload, user_can_request
    parsed = parse_payload(payload)
    if not parsed:
        await message.reply_text("This request link is not valid.", quote=True)
        return True
    user_id = message.from_user.id if message.from_user else None
    if not user_id or not await user_can_request(user_id):
        await message.reply_text(
            "🔒 <b>Requests are for subscribers</b>\n\nYou need an active subscription to request titles. "
            "Choose an option below to get access.",
            quote=True, parse_mode=enums.ParseMode.HTML,
        )
        return False
    if not parsed["episode"]:
        from Backend.helper.web_requests import upcoming_ott_date
        from Backend.helper.ott_radar import _short_date
        due = await upcoming_ott_date(parsed["media_id"])
        if due:
            await message.reply_text(
                f"📅 <b>Not requestable yet</b>\n\nThis title releases on OTT on <b>{escape(_short_date(due))}</b>. "
                "Requests open after the OTT release.",
                quote=True, parse_mode=enums.ParseMode.HTML,
            )
            return True
    try:
        from Backend.helper.stream_requests import queue_stream_request
        result = await queue_stream_request(parsed["media_id"], parsed["media_type"], {"user_id": user_id})
    except Exception as exc:
        LOGGER.error(f"Web request hand-off failed: {exc}")
        await message.reply_text("⚠️ Could not submit the request right now. Please try again later.", quote=True)
        return True
    title = escape(str(result.get("title") or "Your selected title"))
    reason = result.get("reason")
    code = ""
    if parsed["episode"]:
        try:
            season, episode = parsed["media_id"].rsplit(":", 2)[-2:]
            code = f" · S{int(season):02d}E{int(episode):02d}"
        except (ValueError, TypeError):
            code = ""
    card = f"\n\n🎬 <b>{title}</b>{code}"
    # Same wording as the page shown when a request is sent from inside Stremio.
    if reason in ("created", "added", "reopened"):
        text = (
            "✅ <b>Request sent to the admins</b>\n\n"
            "Your request has been delivered. We’ll review it and you’ll receive a Telegram message "
            "when the title is added." + card +
            "\n\n📨 Keep Telegram available — we’ll message you when the admins mark it as added."
        )
    elif reason == "already_available":
        text = ("✅ <b>Already in your library</b>\n\nGood news — this title or requested episode is already "
                "available. Head back to Stremio and try again." + card)
    elif reason == "banned":
        text = "🚫 <b>Requests are disabled</b>\n\nAdmins aren’t accepting requests for this title." + card
    elif reason == "metadata_unresolved":
        text = ("⚠️ <b>Couldn’t identify this title</b>\n\nWe couldn’t verify the title details, so no "
                "request was sent. Please try again later.")
    elif result.get("ok"):
        text = "✅ <b>Request received</b>" + card
    else:
        text = ("⚠️ <b>Request couldn’t be sent</b>\n\nSomething went wrong while submitting your request. "
                "Please try again later.")
    await message.reply_text(text, quote=True, parse_mode=enums.ParseMode.HTML)
    return True


#----- /start: hand out the subscriber onboarding menu, gated by subscription state
@Client.on_message(filters.command("start") & filters.private, group=10)
async def send_start_message(client: Client, message: Message):
    try:
        user_id = (message.from_user.id if message.from_user else None) or (message.sender_chat.id if message.sender_chat else None) or message.chat.id
        payload = message.command[1] if len(message.command or []) > 1 else ""
        if payload.startswith("req-") and await _handle_web_request(message, payload):
            return
        base_url = SettingsManager.current().base_url.rstrip("/")
        addon_url = f"{base_url}/stremio/manifest.json"

        #----- No subscription mode: owner-only, single personal token.
        if not SettingsManager.current().subscription:
            if user_id != Telegram.OWNER_ID:
                return
            user_name = (
                (message.from_user.first_name or message.from_user.username or f"User {user_id}")
                if message.from_user else f"Chat {user_id}"
            )
            try:
                token_doc = await db.ensure_api_token_for_user(user_id, user_name)
            except Exception as exc:
                LOGGER.error("Error ensuring token for free user: %s", exc)
                token_doc = None
            token = token_doc.get("token") if token_doc else None
            await client.send_message(
                chat_id=message.chat.id,
                text=subscriber_overview_text(token),
                parse_mode=enums.ParseMode.HTML,
                reply_markup=subscriber_action_keyboard(token, addon_url=addon_url if not token else None),
                reply_to_message_id=message.id,
            )
            return

        #----- Subscription mode: verify active subscription, else offer plans.
        user = await db.get_user(user_id)
        now = datetime.utcnow()
        is_active = db.is_subscription_active(user, now)
        if not is_active and user and user.get("subscription_status") == "active":
            await db.mark_user_expired(user_id)

        #----- Honour a manual token grant (never-expires or a future token expiry).
        if not is_active:
            token_doc = await db.get_api_token_by_user(user_id)
            if token_doc and (
                token_doc.get("subscription_exempt")
                or (token_doc.get("expires_at") and token_doc["expires_at"] > now)
            ):
                is_active = True

        if not is_active:
            plans = await db.get_subscription_plans()
            allow_free = SettingsManager.current().free_access_requests
            if not plans and not allow_free:
                return await message.reply_text(
                    "<b>Welcome to Caitlin Stream</b>\n\n"
                    "Your place for movies and series. Subscription access is not configured yet. Please contact an administrator for assistance.",
                    quote=True,
                    parse_mode=enums.ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("❔ Help", callback_data="subscriber:help")]
                    ]),
                )

            buttons = [
                [InlineKeyboardButton(
                    f"📅 {plan['days']} days · {_currency_symbol(plan.get('currency'))}{plan['price']}",
                    callback_data=f"plan_{plan['_id']}",
                )]
                for plan in plans
            ]
            if allow_free:
                buttons.append([InlineKeyboardButton("🎁 Request Free Access", callback_data="request_free_access")])
            buttons.append([InlineKeyboardButton("❔ Help", callback_data="subscriber:help")])
            return await message.reply_text(
                "<b>Welcome to Caitlin Stream</b>\n\n"
                "Discover movies and series with Caitlin Stream. An active subscription unlocks your personal addons and collections. Choose a plan below, or request complimentary access if available:",
                reply_markup=InlineKeyboardMarkup(buttons),
                quote=True,
                parse_mode=enums.ParseMode.HTML,
            )

        #----- Active subscriber: create/retrieve their personal token and show the exact setup menu.
        user_name = (user.get("first_name") or user.get("username")) if user else None
        token_doc = await db.ensure_api_token_for_user(user_id, user_name)
        token = token_doc.get("token") if token_doc else None
        await client.send_message(
            chat_id=message.chat.id,
            text=subscriber_overview_text(token),
            parse_mode=enums.ParseMode.HTML,
            reply_markup=subscriber_action_keyboard(token, addon_url=addon_url if not token else None),
            reply_to_message_id=message.id,
        )

    except Exception as exc:
        await message.reply_text(
            "⚠️ <b>Something went wrong</b>\n\nPlease try again in a moment. If the issue continues, contact the administrator.",
            parse_mode=enums.ParseMode.HTML,
        )
        LOGGER.error("Error in /start handler: %s", exc)
