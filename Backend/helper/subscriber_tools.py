"""Shared subscriber onboarding screens and Telegram navigation."""

from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from Backend import db
from Backend.helper.settings_manager import SettingsManager


def _copy_or_open_button(label: str, value: str):
    """Use Telegram's copy-text button when supported, with a URL fallback."""
    try:
        from pyrogram.types import CopyTextButton
        return InlineKeyboardButton(label, copy_text=CopyTextButton(text=value))
    except (ImportError, TypeError, AttributeError):
        return InlineKeyboardButton("🔗 Open Telegram addon manifest", url=value)


def subscriber_action_keyboard(token: str | None, addon_url: str | None = None):
    base = SettingsManager.current().base_url.rstrip("/")
    library_url = f"{base}/library" if base else "/library"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📲 Addons", callback_data="subscriber:addons"),
            InlineKeyboardButton("🗂 Collections", callback_data="subscriber:collections"),
        ],
        [InlineKeyboardButton("📚 Library", url=library_url)],
        [InlineKeyboardButton("❔ Help", callback_data="subscriber:help")],
    ])


def addons_keyboard(token: str | None, tokens: list[dict] | None = None):
    base = SettingsManager.current().base_url.rstrip("/")
    manifest = f"{base}/stremio/{token}/manifest.json" if token else f"{base}/stremio/manifest.json"
    configure = f"{base}/stremio/{token}/configure" if token else f"{base}/stremio/configure"
    return InlineKeyboardMarkup([
        [_copy_or_open_button("📋 Tap to copy Telegram addon", manifest)],
        [InlineKeyboardButton("⚙️ Configure", url=configure)],
        [InlineKeyboardButton("⬅️ Back", callback_data="subscriber:home")],
    ])


def collections_keyboard(mask: str = "0000"):
    labels = [
        ("Streaming Services", "streaming"),
        ("Genres", "genres"),
        ("Regional & Spotlight", "regional"),
        ("Franchises & Universes", "franchise"),
    ]
    mask = (str(mask or "0000") + "0000")[:4]
    rows = []
    for index in range(0, len(labels), 2):
        row = []
        for label, key in labels[index:index + 2]:
            position = [item[1] for item in labels].index(key)
            selected = mask[position] == "1"
            row.append(InlineKeyboardButton(
                f"{'✅' if selected else '▫️'} {label}",
                callback_data=f"collections:toggle:{key}:{mask}",
            ))
        rows.append(row)
    rows.append([InlineKeyboardButton(
        f"{'✅' if mask == '1111' else '⭐'} All",
        callback_data=f"collections:all:{'0000' if mask == '1111' else '1111'}",
    )])
    rows.append([
        InlineKeyboardButton("⚡ Generate", callback_data=f"collections:generate:{mask}"),
        InlineKeyboardButton("⬅️ Back", callback_data="subscriber:home"),
    ])
    return InlineKeyboardMarkup(rows)


def subscriber_overview_text(token: str | None) -> str:
    return (
        "<b>👋 Welcome to Caitlin Stream</b>\n\n"
        "Your home for movies and series.\n\n"
        "<b>GET STARTED</b>\n\n"
        "<b>1. Install your addons</b>\n"
        "Open <b>Addons</b> and install your Telegram addon.\n\n"
        "<b>2. Choose your collections</b>\n"
        "Open <b>Collections</b> to select the channels and categories you want.\n\n"
        "<b>3. Start watching</b>\n"
        "Open your Stremio-compatible app and enjoy your content.\n\n"
        "Need help? Open <b>Help</b> for setup instructions, answers and support."
    )


async def subscriber_help_text(user_id: int) -> str:
    registered = await db.has_registered_token(user_id)
    lines = [
        "🧭 <b>CAITLIN BOT HELP</b>",
        "",
        "🚀 <b>GETTING STARTED</b>",
        "• <code>/start</code> — Open your account and setup menu",
        "• <code>/help</code> — Show this guide",
        "",
        "📱 <b>INSTALL ADDONS</b>",
        "1. Open <b>Addons</b> from the /start menu.",
        "2. Copy and install the <b>Telegram</b> addon.",
        "3. In your Stremio-compatible app, open <b>Addons → Add addon by URL</b>.",
        "4. Paste the manifest URL and install the addon.",
        "",
        "🗂 <b>NUVIO COLLECTIONS</b>",
        "1. Open <b>Collections</b> and select the groups you want (or choose All).",
        "2. Tap <b>Generate</b>, then open the link.",
        "3. Tap <b>Copy JSON</b> on the page.",
        "4. In Nuvio, go to <b>Settings → Layout → Collections</b> and paste the JSON.",
        "",
        "🎬 <b>REQUEST A MISSING TITLE</b>",
        "Use the <b>Request</b> action on an empty stream listing. You will be notified when the title is added.",
        "",
        "📤 <b>ADD MEDIA</b>",
        "Forward a video or document to this chat. Use a clear filename; an IMDb link in the caption helps identify the title.",
        "",
        "🧲 <b>TORRENT CHECK</b>",
        "Send a <code>.torrent</code> file or magnet link. Use <code>/cancel</code> to stop your latest active check.",
        "",
        "📡 <b>OTT RADAR</b>",
        "Use <code>/ott</code> to browse released and upcoming Hollywood (English), Hindi, Malayalam, Tamil and Telugu OTT titles. Listings include titles even when they are not indexed in Caitlin.",
        "",
        "🔔 <b>OTT NOTIFICATIONS</b>",
        "Use <code>/notify title name</code> to follow a movie or series. Caitlin will message you when its OTT date is announced, changes, or it becomes available. Use <code>/notify</code> or <code>/watchlist</code> to manage your list.",
        "",
        "🎞 <b>FIX A TITLE MATCH</b>",
        "Reply to the uploaded media or its indexing confirmation with <code>/imdb https://www.imdb.com/title/tt1234567/</code>. For torrents, reply to the per-file confirmation.",
        "",
        "💬 <b>CONTACT THE TEAM</b>",
        "Send your message here and an admin will get back to you.",
        "",
        "📖 <b>MORE HELP</b>",
        "Check the pinned guide in the announcement channel or contact an admin.",
    ]
    if registered:
        lines.extend([
            "",
            "<b>Your account</b>",
            "<b>/status</b> — Check subscription status and expiry",
            "<b>/history</b> — View recent playback activity",
            "<b>/stats</b> — View server and library statistics",
        ])
    else:
        lines.extend(["", "🔐 Subscribe and register your addon to unlock account commands."])
    return "\n".join(lines)


async def subscriber_picker(message, page: str = "0", prefix: str = "dm"):
    """Show a paginated picker of registered Telegram users for owner messaging."""
    try:
        page_number = max(0, int(page))
    except (TypeError, ValueError):
        page_number = 0
    page_size = 8
    users = await db.list_registered_token_users(page_number, page_size)
    has_next = len(users) > page_size
    users = users[:page_size]
    rows = []
    for item in users:
        user_id = int(item.get("_id") or 0)
        if user_id <= 0:
            continue
        label = str(item.get("name") or f"User {user_id}").strip()
        if len(label) > 32:
            label = label[:29] + "..."
        rows.append([InlineKeyboardButton(
            f"{label} · {user_id}", callback_data=f"{prefix}:scope:{user_id}"
        )])
    navigation = []
    if page_number:
        navigation.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"{prefix}:users:{page_number - 1}"))
    if has_next:
        navigation.append(InlineKeyboardButton("Next ➡️", callback_data=f"{prefix}:users:{page_number + 1}"))
    if navigation:
        rows.append(navigation)
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data=f"{prefix}:home")])
    text = "Select a registered user:" if users else "No registered users found."
    markup = InlineKeyboardMarkup(rows)
    await message.reply_text(text, reply_markup=markup)
