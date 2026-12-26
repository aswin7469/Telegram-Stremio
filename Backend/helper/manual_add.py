import re
import html
from typing import Optional, Tuple

from Backend.helper.encrypt import decode_string
from Backend.helper.metadata.common import ID_REFS
from Backend.helper.metadata import build_id_link, caption_with_id, caption_with_links, has_raw_ref, parse_media_name
from Backend.helper.pyro import clean_filename, finalize_media_name, get_readable_file_size, is_media, message_has_thumb
from Backend.helper.split_files import parse_split_info, strip_part_suffix
from Backend.logger import LOGGER
from Backend.helper.task_manager import edit_message

_PRIVATE_LINK = re.compile(r"t\.me/c/(\d+)(?:/\d+)*/(\d+)")
_PUBLIC_LINK = re.compile(r"t\.me/([A-Za-z][\w]{3,})/(?:\d+/)?(\d+)")


#----- Parse a Telegram post link into (chat_ref, msg_id).
#----- chat_ref is a full -100 int for private channels or a @username string for public ones.
def parse_telegram_link(url: str) -> Tuple[Optional[object], Optional[int]]:
    url = (url or "").strip()
    private = _PRIVATE_LINK.search(url)
    if private:
        return int(f"-100{private.group(1)}"), int(private.group(2))
    public = _PUBLIC_LINK.search(url)
    if public:
        return public.group(1), int(public.group(2))
    return None, None


_TELEGRAM_LINK = re.compile(r"https?://t\.me/(?:c/\d+|[A-Za-z][\w]{3,})/(?:\d+/)?\d+", re.I)




def expand_telegram_link_range(value: str, max_messages: int = 1000) -> list[str]:
    """Expand `message-link - message-link` into every inclusive message URL.

    A range must refer to the same Telegram chat and be in ascending order.
    A normal single message URL is returned unchanged.
    """
    value = (value or "").strip()
    links = _TELEGRAM_LINK.findall(value)
    if len(links) <= 1:
        return [value] if value else []
    if len(links) != 2:
        raise ValueError("Enter one Telegram link or a range with exactly two endpoint links.")
    first_chat, first_id = parse_telegram_link(links[0])
    last_chat, last_id = parse_telegram_link(links[1])
    if first_chat is None or last_chat is None:
        raise ValueError("Could not parse both Telegram range endpoints.")
    if str(first_chat) != str(last_chat):
        raise ValueError("Both Telegram range links must belong to the same channel.")
    if last_id < first_id:
        raise ValueError("The ending message number must be greater than the starting number.")
    count = last_id - first_id + 1
    if count > max_messages:
        raise ValueError(f"That range contains {count} messages. The maximum per manual add is {max_messages}.")
    # Preserve the endpoint's public/private URL form and channel identifier.
    prefix = links[0][:links[0].rfind("/") + 1]
    return [f"{prefix}{msg_id}" for msg_id in range(first_id, last_id + 1)]


#----- Map a video pixel height to a standard quality label
def quality_from_height(height: int) -> str:
    if not height:
        return ""
    for threshold, label in ((1800, "2160p"), (1200, "1440p"), (900, "1080p"),
                             (620, "720p"), (400, "480p"), (260, "360p")):
        if height >= threshold:
            return label
    return "240p"


#----- Fetch a message and return the stream fields the manual-add flow needs.
async def resolve_telegram_message(client, url: str = None, chat_id=None, msg_id=None) -> dict:
    if url:
        chat_ref, msg_id = parse_telegram_link(url)
        if chat_ref is None:
            raise ValueError("Could not read that Telegram link. Use a t.me/c/... or t.me/<channel>/... message link.")
    elif chat_id and msg_id:
        chat_ref = int(f"-100{str(chat_id).replace('-100', '')}")
        msg_id = int(msg_id)
    else:
        raise ValueError("Provide a Telegram message link, or a chat id and message id.")

    message = await client.get_messages(chat_ref, msg_id)
    if not message or getattr(message, "empty", False):
        raise ValueError("That message was not found. Make sure the bot is in the channel.")

    media = is_media(message)
    if not media:
        raise ValueError("That message has no downloadable file.")

    #----- Prefer the caption over the raw file name, then normalise it to the exact
    #----- filename receiver.py stores (clean, split-suffix stripped, video extension).
    caption = (getattr(message, "caption", None) or "").strip()
    raw_name = caption or getattr(media, "file_name", None) or "video"
    cleaned = clean_filename(raw_name)
    split_info = parse_split_info(cleaned)
    raw_size = getattr(media, "file_size", 0) or 0
    parsed = parse_media_name(strip_part_suffix(cleaned) if split_info else cleaned)
    file_name = finalize_media_name(raw_name, bool(split_info))

    #----- Real video dimensions beat the filename; documents fall back to the name
    height = getattr(media, "height", 0) or 0
    quality = quality_from_height(height) or parsed.get("quality") or ""

    #----- Original upload date (forward source if forwarded, else this message's date)
    original_date = getattr(message, "forward_date", None) or getattr(message, "date", None)
    upload_year = original_date.year if original_date else 0

    return {
        "chat_id": str(message.chat.id).replace("-100", ""),
        "msg_id": message.id,
        "caption": message.caption or "",
        "file_name": getattr(media, "file_name", None) or "",
        "name": file_name,
        "raw_size": raw_size,
        "size": get_readable_file_size(raw_size),
        "quality": quality,
        "season": parsed.get("season"),
        "episode": parsed.get("episode"),
        "width": getattr(media, "width", 0) or 0,
        "height": height,
        "has_thumb": message_has_thumb(message),
        "upload_year": upload_year,
        "split_key": split_info[0] if split_info else None,
        "part_number": split_info[1] if split_info else None,
    }



#----- True when every IMDb/TMDB reference in the text points at this title
def tagged_for(text: str, info: dict) -> bool:
    imdb, tmdb = str(info.get("imdb_id") or ""), str(info.get("tmdb_id") or "")
    path = "movie" if info.get("media_type", "movie") == "movie" else "tv"
    refs = ID_REFS.findall(text or "")
    return bool(refs) and all(
        (imdb.startswith("tt") and re.search(rf"{imdb}(?!\d)", r, re.I))
        or (tmdb.isdigit() and int(tmdb) > 0 and re.search(rf"/{path}/{tmdb}(?!\d)", r))
        for r in refs
    )


_CAPTION_FILENAME = re.compile(
    r"(?im)^\s*[_`*]*([^\r\n`*<>]+?\.(?:mkv|mp4|m4v|avi|mov|wmv|flv|webm|mpeg|mpg|ts|m2ts|3gp))[_`*]*\s*$"
)


def _full_media_filename(message) -> str:
    """Prefer a release filename embedded in the caption, then Telegram's file name."""
    media = message.video or message.document
    caption = str(getattr(message, "caption", None) or "")
    match = _CAPTION_FILENAME.search(caption)
    if match:
        return html.unescape(match.group(1).strip())
    actual_name = str(getattr(media, "file_name", None) or "").strip()
    if actual_name and re.search(r"\.[a-z0-9]{2,5}$", actual_name, re.I):
        return html.unescape(actual_name)
    return ""


def _matched_provider_link(metadata_info: dict):
    """Return a canonical link for the provider that best identifies this match."""
    media_type = str(metadata_info.get("media_type") or "").lower()
    imdb_id = str(metadata_info.get("imdb_id") or "").strip()
    tmdb_id = metadata_info.get("tmdb_id")
    tvdb_id = metadata_info.get("tvdb_id")
    kitsu_id = metadata_info.get("kitsu_id")

    def valid_numeric(value):
        return value is not None and str(value).lstrip("-").isdigit() and int(value) > 0

    if media_type == "anime" and kitsu_id is not None and str(kitsu_id).strip():
        return f"https://kitsu.io/anime/{html.escape(str(kitsu_id), quote=True)}", "Kitsu"
    if media_type in ("tv", "series", "anime") and valid_numeric(tvdb_id):
        return f"https://thetvdb.com/dereferrer/series/{int(tvdb_id)}", "TVDB"
    if imdb_id.startswith("tt"):
        return f"https://www.imdb.com/title/{imdb_id}/", "IMDb"
    if valid_numeric(tmdb_id):
        path = "tv" if media_type in ("tv", "series") else "movie"
        return f"https://www.themoviedb.org/{path}/{int(tmdb_id)}", "TMDB"
    if kitsu_id is not None and str(kitsu_id).strip():
        return f"https://kitsu.io/anime/{html.escape(str(kitsu_id), quote=True)}", "Kitsu"
    return None, None


def build_cleanup_caption(message, metadata_info: dict) -> str:
    """Build the canonical caption used by both live ingestion and media export."""
    media = message.video or message.document
    raw_filename = _full_media_filename(message)
    if not raw_filename:
        raw_filename = str(getattr(media, "file_name", None) or "").strip()
    if not raw_filename:
        # Last-resort fallback to the same joined release/search title used for matching.
        raw_filename = str(metadata_info.get("search_title") or metadata_info.get("filename") or
                           metadata_info.get("name") or metadata_info.get("title") or "media").strip()
    # Telegram captions should contain a real filename with an extension.
    if not re.search(r"\.[a-z0-9]{2,5}$", raw_filename, re.I):
        raw_filename = f"{raw_filename}.mkv"
    raw_filename = re.sub(r"\s+", " ", raw_filename).strip()

    from Backend.helper.pyro import get_readable_file_size
    size = get_readable_file_size(getattr(media, "file_size", 0) or 0)
    chat = getattr(message, "chat", None)
    db_name = (getattr(chat, "title", None) or getattr(chat, "username", None)
               or str(getattr(chat, "id", "Unknown channel")))

    title = str(metadata_info.get("title") or metadata_info.get("title_english") or "").strip()
    year = metadata_info.get("release_year") or metadata_info.get("year")
    display_title = f"{title} {year}" if title and year else title
    if metadata_info.get("media_type") in ("tv", "series", "anime"):
        season = metadata_info.get("season_number")
        episode = metadata_info.get("episode_number")
        if season is not None and episode is not None:
            display_title = f"{display_title} S{int(season):02d}E{int(episode):02d}"

    link, link_label = _matched_provider_link(metadata_info)
    lines = [
        html.escape(raw_filename, quote=False),
        "",
        f"Title: <code>{html.escape(display_title or title or 'Unknown', quote=False)}</code>",
        f"Size: {html.escape(str(size), quote=False)}",
    ]
    # A source/provider link is useful only when metadata returned a real provider ID.
    # Without one, keep the caption intentionally minimal: filename, title and size.
    if link:
        lines.extend([
            f"DB: {html.escape(str(db_name), quote=False)}",
            f'<a href="{html.escape(link, quote=True)}">{link_label}</a>',
        ])
    return "\n".join(lines)


async def stamp_caption_with_id(message, metadata_info: dict) -> bool:
    try:
        from Backend.helper.settings_manager import SettingsManager
        settings = SettingsManager.current()
        if not settings.cleanup_captions:
            if not has_raw_ref(message.caption) and tagged_for(caption_with_links(message), metadata_info):
                return False
        media = message.video or message.document
        base = (getattr(message, "caption", None) or getattr(media, "file_name", None) or "")
        new_caption = build_cleanup_caption(message, metadata_info) if settings.cleanup_captions else caption_with_id(base, metadata_info)
        if not new_caption:
            return False
        await edit_message(message.chat.id, message.id, new_caption, client=getattr(message, "_client", None))
        return True
    except Exception as e:
        LOGGER.warning(f"[Caption] Could not stamp id on message {getattr(message, 'id', '?')}: {e}")
        return False


async def stamp_caption_by_ref(client, chat_id, msg_id, metadata_info: dict) -> bool:
    try:
        chat_ref = int(f"-100{str(chat_id).replace('-100', '')}")
        message = await client.get_messages(chat_ref, int(msg_id))
        if not message or getattr(message, "empty", False):
            return False
        return await stamp_caption_with_id(message, metadata_info)
    except Exception as e:
        LOGGER.warning(f"[Caption] Could not stamp id on message {msg_id}: {e}")
        return False


#----- Re-tag every file of a title with its IMDB deeplink (wrong or raw links are replaced)
async def retag_media(client, media_type: str, doc: dict) -> int:
    info = {"imdb_id": doc.get("imdb_id"), "tmdb_id": doc.get("tmdb_id"), "media_type": media_type}
    qualities = (doc.get("telegram") or []) if media_type == "movie" else [
        q for s in doc.get("seasons") or [] for e in s.get("episodes") or [] for q in e.get("telegram") or []
    ]
    refs = []
    for q in qualities:
        if q.get("parts"):
            refs += [(p["chat_id"], p["msg_id"]) for p in q["parts"]]
        else:
            try:
                d = await decode_string(q["id"])
                refs.append((d["chat_id"], d["msg_id"]))
            except Exception:
                continue
    for chat_id, msg_id in refs:
        await stamp_caption_by_ref(client, chat_id, msg_id, info)
    return len(refs)
