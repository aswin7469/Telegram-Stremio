"""Coordinate dashboard and Telegram alerts after maintenance scans complete."""
from __future__ import annotations

import asyncio

_completed = {"dead_links": False, "low_quality": False}
_last_notified = None
_lock = asyncio.Lock()


def task_started(kind: str) -> None:
    if kind in _completed:
        _completed[kind] = False


async def task_completed(kind: str, db, low_quality_manager=None) -> None:
    """Notify only after both scan types have completed successfully."""
    global _last_notified
    if kind not in _completed:
        return
    _completed[kind] = True
    if not all(_completed.values()):
        return
    async with _lock:
        if not all(_completed.values()):
            return
        try:
            dead = await db.get_all_dead_links()
            low_quality = list((low_quality_manager.state if low_quality_manager else {}).get("entries") or [])
            signature = (len(dead), len(low_quality))
            if not any(signature) or signature == _last_notified:
                return
            _last_notified = signature
            import Backend.pyrofork.bot as botmod
            from Backend.config import Telegram
            from Backend.helper.settings_manager import SettingsManager
            from pyrogram.enums.parse_mode import ParseMode
            from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
            bot = getattr(botmod, "StreamBot", None)
            if bot is None or not Telegram.OWNER_ID:
                return
            base_url = str(getattr(Telegram, "BASE_URL", "") or SettingsManager.current().base_url or "").rstrip("/")
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("🛠 Open Tasks", url=f"{base_url}/admin/tools")
            ]]) if base_url else None
            await bot.send_message(
                int(Telegram.OWNER_ID),
                "🧹 <b>Maintenance scans completed</b>\n\n"
                f"🔗 <b>Dead links found:</b> {len(dead)}\n"
                f"📉 <b>Low-quality files found:</b> {len(low_quality)}",
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
        except Exception:
            # Maintenance scans must not fail because a notification could not be sent.
            from Backend.logger import LOGGER
            LOGGER.warning("[CleanupAlerts] Could not send maintenance findings notification.", exc_info=True)
