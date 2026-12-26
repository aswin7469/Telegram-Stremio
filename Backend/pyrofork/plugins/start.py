from datetime import datetime
from html import escape

from pyrogram import Client, enums, filters
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from Backend import db
from Backend.config import Telegram
from Backend.helper.settings_manager import SettingsManager
from Backend.helper.utils import addon_links_text
from Backend.logger import LOGGER

def _currency_symbol(code):
    return {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "AUD": "A$", "CAD": "C$", "SGD": "S$", "AED": "د.إ", "BRL": "R$"}.get((code or "INR").upper(), f"{(code or 'INR')} ")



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


#----- /start: hand out the Stremio addon link, gated by subscription state
@Client.on_message(filters.command('start') & filters.private, group=10)
async def send_start_message(client: Client, message: Message):
    try:
        user_id = (message.from_user.id if message.from_user else None) or (message.sender_chat.id if message.sender_chat else None) or message.chat.id
        payload = message.command[1] if len(message.command or []) > 1 else ""
        if payload.startswith("req-") and await _handle_web_request(message, payload):
            return
        base_url = SettingsManager.current().base_url
        addon_url = f"{base_url}/stremio/manifest.json"

        #----- No subscription mode: owner-only, single personal token
        if not SettingsManager.current().subscription:
            if user_id != Telegram.OWNER_ID:
                return
            user_name = (message.from_user.first_name or message.from_user.username or f"User {user_id}") if message.from_user else f"Chat {user_id}"
            try:
                token_doc = await db.add_api_token(name=user_name, user_id=user_id)
                links = addon_links_text(token_doc["token"])
            except Exception as e:
                LOGGER.error(f"Error ensuring token for free user: {e}")
                links = f"🧩 <b>Addon Manifest URL:</b>\n<code>{addon_url}</code>"

            await message.reply_text(
                '🎉 <b>Welcome to the Telegram Stremio Media Server!</b>\n\n'
                'Here are your personal links:\n\n' + links,
                quote=True,
                parse_mode=enums.ParseMode.HTML
            )
            return

        #----- Subscription mode: verify active subscription, else offer plans
        user = await db.get_user(user_id)
        now = datetime.utcnow()

        is_active = db.is_subscription_active(user, now)
        if not is_active and user and user.get("subscription_status") == "active":
            await db.mark_user_expired(user_id)

        #----- Honour a manual token grant (never-expires or a future token expiry)
        if not is_active:
            token_doc = await db.get_api_token_by_user(user_id)
            if token_doc and (token_doc.get("subscription_exempt")
                              or (token_doc.get("expires_at") and token_doc["expires_at"] > now)):
                is_active = True

        if not is_active:
            plans = await db.get_subscription_plans()
            allow_free = SettingsManager.current().free_access_requests
            if not plans and not allow_free:
                return await message.reply_text(
                    '<b>Welcome to the Telegram Stremio Private Group!</b>\n\n'
                    'Currently, no subscription plans are set up. Please contact the administrator.',
                    quote=True,
                    parse_mode=enums.ParseMode.HTML
                )

            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton(f"{plan['days']} Days - {_currency_symbol(plan.get('currency'))}{plan['price']}", callback_data=f"plan_{plan['_id']}")]
                for plan in plans
            ] + ([[InlineKeyboardButton("🎁 Request Free Access", callback_data="request_free_access")]] if allow_free else []))
            return await message.reply_text(
                '<b>Welcome to the Telegram Stremio Private Group!</b>\n\n'
                'Access to this bot and the Stremio Addon requires an active subscription.\n'
                'Please select a subscription plan below to continue:',
                reply_markup=keyboard,
                quote=True,
                parse_mode=enums.ParseMode.HTML
            )

        #----- Active subscriber: return their token link, creating one if missing
        user_name = (user.get("first_name") or user.get("username")) if user else None
        token_doc = await db.ensure_api_token_for_user(user_id, user_name)
        if token_doc and token_doc.get("token"):
            links = addon_links_text(token_doc["token"])
        else:
            links = f"🧩 <b>Addon Manifest URL:</b>\n<code>{addon_url}</code>"

        await message.reply_text(
            '🎉 <b>Welcome back to the Telegram Stremio Subscription Manager!</b>\n\n'
            'Your subscription is active. Here are your personal links:\n\n' + links,
            quote=True,
            parse_mode=enums.ParseMode.HTML
        )

    except Exception as e:
        await message.reply_text(f"⚠️ Error: {e}")
        LOGGER.error(f"Error in /start handler: {e}")
