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





def _subscriber_home_text() -> str:
    return (
        "<b>👋 Welcome to CaitlinStream</b>\\n\\n"
        "Your home for movies and series.\\n\\n"
        "<b>GET STARTED</b>\\n"
        "1. Install your Telegram addon in your Stremio-compatible app.\\n"
        "2. Add collections in Nuvio if you use them.\\n"
        "3. Open your app and start watching.\\n\\n"
        "Tap Help for setup instructions, title requests, media uploads and support."
    )


def _subscriber_home_keyboard(base_url: str, token: str | None = None):
    base = (base_url or "").rstrip("/")
    manifest = f"{base}/stremio/{token}/manifest.json" if token else f"{base}/stremio/manifest.json"
    configure = f"{base}/stremio/{token}/configure" if token else f"{base}/stremio/configure"
    rows = [[InlineKeyboardButton("📲 Install Telegram Addon", url=manifest)]]
    if base:
        rows.append([InlineKeyboardButton("⚙️ Configure Addon", url=configure)])
        rows.append([InlineKeyboardButton("📚 Open Library", url=f"{base}/library")])
    rows.append([InlineKeyboardButton("❔ Help & Setup Guide", callback_data="caitlin:help")])
    return InlineKeyboardMarkup(rows)


def _subscriber_help_text(registered: bool = False) -> str:
    lines = [
        "🧭 <b>CAITLINSTREAM HELP</b>",
        "",
        "🚀 <b>GETTING STARTED</b>",
        "• <code>/start</code> — Open your account and setup menu",
        "• <code>/help</code> — Show this guide",
        "",
        "📱 <b>INSTALL ADDONS</b>",
        "1. Open Install Telegram Addon from the /start menu.",
        "2. In your app, open Addons → Add addon by URL.",
        "3. Paste the manifest URL and install the addon.",
        "4. Use Configure Addon to customize the Telegram addon.",
        "",
        "🗂 <b>NUVIO COLLECTIONS</b>",
        "1. Install your Telegram addon first.",
        "2. Open the Collections page from your server's web dashboard.",
        "3. Select the groups you want and generate the collection configuration.",
        "4. Copy the JSON and paste it in Nuvio → Settings → Layout → Collections.",
        "",
        "🎬 <b>REQUEST A MISSING TITLE</b>",
        "Use the Request action on an empty stream listing. You will be notified when the title is added.",
        "",
        "📤 <b>ADD MEDIA</b>",
        "Forward a video or document to this chat. Use a clear filename; an IMDb link in the caption helps identify the title.",
        "",
        "🧲 <b>TORRENT CHECK</b>",
        "Send a .torrent file or magnet link. Use /cancel to stop your latest active check.",
        "",
        "📡 <b>OTT RADAR & NOTIFICATIONS</b>",
        "Use /ott to browse OTT releases. Use /notify title name to follow a movie or series; use /notify or /watchlist to manage your list.",
        "",
        "🎞 <b>FIX A TITLE MATCH</b>",
        "Reply to the uploaded media or indexing confirmation with /imdb https://www.imdb.com/title/tt1234567/.",
        "",
        "💬 <b>CONTACT THE TEAM</b>",
        "Send your message here and an admin will get back to you.",
        "",
        "📖 <b>MORE HELP</b>",
        "Check the pinned guide in the announcement channel or contact an admin.",
    ]
    if registered:
        lines.extend(["", "<b>ACCOUNT COMMANDS</b>", "/status — Check subscription status and expiry", "/history — View recent playback activity", "/stats — View server and library statistics"])
    return "\\n".join(lines)


@Client.on_message(filters.command("help") & filters.private, group=10)
async def subscriber_help_command(client: Client, message: Message):
    user_id = message.from_user.id if message.from_user else 0
    try:
        registered = bool(await db.has_registered_token(user_id))
    except Exception:
        registered = False
    await message.reply_text(
        _subscriber_help_text(registered),
        quote=True,
        parse_mode=enums.ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Start", callback_data="caitlin:home")]]),
    )


@Client.on_callback_query(filters.regex(r"^caitlin:(help|home)$"))
async def subscriber_start_navigation(client: Client, query):
    if not query.from_user or not query.message or query.message.chat.id != query.from_user.id:
        return await query.answer("Open this menu in your private bot chat.", show_alert=True)
    action = query.matches[0].group(1)
    if action == "help":
        try:
            registered = bool(await db.has_registered_token(query.from_user.id))
        except Exception:
            registered = False
        await query.message.edit_text(
            _subscriber_help_text(registered),
            parse_mode=enums.ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Start", callback_data="caitlin:home")]]),
        )
    else:
        token_doc = await db.get_api_token_by_user(query.from_user.id)
        token = token_doc.get("token") if token_doc else None
        await query.message.edit_text(
            _subscriber_home_text(),
            parse_mode=enums.ParseMode.HTML,
            reply_markup=_subscriber_home_keyboard(SettingsManager.current().base_url, token),
        )
    await query.answer()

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

            token = token_doc.get("token") if "token_doc" in locals() and token_doc else None
            await message.reply_text(
                _subscriber_home_text() + "\n\n" + links,
                quote=True,
                parse_mode=enums.ParseMode.HTML,
                reply_markup=_subscriber_home_keyboard(base_url, token),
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
                    '<b>Welcome to CaitlinStream!</b>\n\n'
                    'No subscription plans are currently available. Please contact the administrator or open Help for setup guidance.',
                    quote=True,
                    parse_mode=enums.ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❔ Help & Setup Guide", callback_data="caitlin:help")]])
                )

            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton(f"{plan['days']} Days - {_currency_symbol(plan.get('currency'))}{plan['price']}", callback_data=f"plan_{plan['_id']}")]
                for plan in plans
            ] + ([[InlineKeyboardButton("🎁 Request Free Access", callback_data="request_free_access")]] if allow_free else [])
              + [[InlineKeyboardButton("❔ Help & Setup Guide", callback_data="caitlin:help")]])
            return await message.reply_text(
                '<b>Welcome to CaitlinStream!</b>\n\n'
                'Access to this bot and the Telegram addon requires an active subscription.\n'
                'Please select a plan below to continue, or open Help for setup guidance:',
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
            _subscriber_home_text() + "\n\n" + links,
            quote=True,
            parse_mode=enums.ParseMode.HTML,
            reply_markup=_subscriber_home_keyboard(base_url, token_doc.get("token") if token_doc else None),
        )

    except Exception as e:
        await message.reply_text(f"⚠️ Error: {e}")
        LOGGER.error(f"Error in /start handler: {e}")
