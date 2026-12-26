import asyncio

from fastapi import APIRouter, Depends, HTTPException
from pyrogram import enums
from pyrogram.errors import FloodWait

from Backend import db
from Backend.fastapi.security.credentials import require_auth
from Backend.logger import LOGGER

router = APIRouter()
_broadcast: asyncio.Task | None = None


def _text(payload: dict) -> str:
    text = str(payload.get("text") or "").strip()
    if not 1 <= len(text) <= 3500:
        raise HTTPException(status_code=400, detail="Message must be 1 to 3500 characters.")
    return text


async def _send(user_id: int, text: str) -> None:
    from Backend.pyrofork.bot import StreamBot
    await StreamBot.send_message(user_id, text, parse_mode=enums.ParseMode.DISABLED)


async def _deliver(user_ids: list, text: str) -> None:
    sent = 0
    for user_id in user_ids:
        try:
            try:
                await _send(int(user_id), text)
            except FloodWait as exc:
                await asyncio.sleep(int(exc.value) + 1)
                await _send(int(user_id), text)
            sent += 1
        except Exception as exc:
            LOGGER.warning(f"Broadcast to {user_id} failed: {type(exc).__name__}")
        await asyncio.sleep(1)
    LOGGER.info(f"Broadcast finished: {sent}/{len(user_ids)} delivered")


@router.post("/api/admin/access/users/{user_id}/message")
async def message_user(user_id: int, payload: dict, _: bool = Depends(require_auth)):
    text = _text(payload)
    if not await db.has_registered_token(user_id):
        raise HTTPException(status_code=404, detail="No addon token is linked to this user.")
    try:
        await _send(user_id, text)
    except Exception:
        raise HTTPException(status_code=502, detail="Telegram could not deliver this message.")
    return {"status": "sent"}


@router.post("/api/admin/access/broadcast/message")
async def broadcast(payload: dict, _: bool = Depends(require_auth)):
    global _broadcast
    text = _text(payload)
    if _broadcast and not _broadcast.done():
        raise HTTPException(status_code=409, detail="A broadcast is already running.")
    user_ids = await db.get_registered_user_ids()
    _broadcast = asyncio.create_task(_deliver(user_ids, text))
    return {"status": "started", "total": len(user_ids)}
