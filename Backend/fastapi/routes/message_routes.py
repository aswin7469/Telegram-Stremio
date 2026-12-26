import asyncio
import uuid
from datetime import datetime, timezone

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
    delivery = str(payload.get("delivery") or "bot").lower()
    if delivery not in {"bot", "stream"}:
        raise HTTPException(status_code=400, detail="Delivery must be 'bot' or 'stream'.")
    if _broadcast and not _broadcast.done():
        raise HTTPException(status_code=409, detail="A broadcast is already running.")

    registered = {int(uid) for uid in await db.get_registered_user_ids() if uid}
    if payload.get("all_users") is True:
        user_ids = sorted(registered)
    else:
        raw_ids = payload.get("user_ids") or []
        if not isinstance(raw_ids, list):
            raise HTTPException(status_code=400, detail="user_ids must be a list.")
        try:
            requested = {int(uid) for uid in raw_ids if int(uid) > 0}
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid Telegram user ID.")
        user_ids = sorted(requested & registered)
        if not user_ids:
            raise HTTPException(status_code=400, detail="Select at least one registered user.")

    if delivery == "stream":
        # "All registered users" is represented by one common listing;
        # an explicit selection creates one private listing per recipient.
        collection = db.dbs["tracking"]["broadcast_stream_messages"]
        message_id = uuid.uuid4().hex
        now = datetime.now(timezone.utc)
        if payload.get("all_users") is True:
            await collection.insert_one({
                "_id": message_id, "scope": "common", "user_id": None,
                "text": text, "created_at": now, "active": True,
            })
            return {"status": "sent", "delivery": "stream", "scope": "common", "total": len(registered)}
        docs = [{
            "_id": uuid.uuid4().hex,
            "scope": "user", "user_id": int(uid), "text": text,
            "created_at": now, "active": True,
        } for uid in user_ids]
        if docs:
            await collection.insert_many(docs)
        return {"status": "sent", "delivery": "stream", "scope": "user", "total": len(user_ids)}

    _broadcast = asyncio.create_task(_deliver(user_ids, text))
    return {"status": "started", "total": len(user_ids)}


@router.get("/api/admin/access/broadcast/streams")
async def broadcast_stream_activity(_: bool = Depends(require_auth)):
    analytics = await db.get_stream_analytics(limit=100)
    token_docs = await db.get_all_api_tokens()
    token_users = {
        str(doc.get("token")): {
            "user_id": doc.get("user_id"),
            "user_name": doc.get("name") or f"User {doc.get('user_id')}",
        }
        for doc in token_docs if doc.get("token")
    }
    rows = []
    for row in analytics.get("recent", []):
        user = token_users.get(str(row.pop("token", "")), {})
        rows.append({
            **row,
            "user_id": user.get("user_id"),
            "user_name": row.get("user_name") or user.get("user_name") or "Common",
        })
    return {"streams": rows}
