"""Forward source-channel media into a configured manual-add channel and index it there."""
from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime
from typing import Any

from Backend.helper.metadata.parse import parse_media_name
from Backend.helper.pyro import clean_filename
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER


class MediaImportManager:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._db = None
        self._restart_requested = False
        self._restart_checkpoint = asyncio.Event()
        self._resume = asyncio.Event()
        self._resume.set()
        self._activity_gate = asyncio.Event()
        self._activity_gate.set()
        self._activity_paused = False
        self._cancel = False
        self.state: dict[str, Any] = self._blank()

    @staticmethod
    def _blank() -> dict:
        return {
            "status": "idle", "source_channel": None, "destination_channel": None,
            "start_id": None, "end_id": None, "scanned": 0, "forwarded": 0,
            "indexed": 0, "failed": 0, "current": "", "errors": [],
            "last_message_id": None, "resume_on_boot": False,
            "started_at": None, "finished_at": None,
        }

    async def load(self, db) -> None:
        self._db = db
        try:
            doc = await db.dbs["tracking"]["task_progress"].find_one({"_id": "media_import"})
        except Exception as exc:
            LOGGER.warning("[MediaImport] Could not load saved progress: %s", exc)
            doc = None
        if doc:
            doc.pop("_id", None)
            self.state = {**self._blank(), **doc}
            if self.state.get("cancel_requested") and self.state.get("status") in {"running", "paused", "cancelling"}:
                self.state.update(status="cancelled", resume_on_boot=False)
                await self._persist()
            if self.state.get("status") in {"running", "cancelling"}:
                self.state["status"] = "paused"
                self.state["resume_on_boot"] = True
                await self._persist()

    async def _persist(self) -> None:
        if self._db is None:
            return
        try:
            await self._db.dbs["tracking"]["task_progress"].update_one(
                {"_id": "media_import"}, {"$set": dict(self.state)}, upsert=True
            )
        except Exception as exc:
            LOGGER.warning("[MediaImport] Could not persist progress: %s", exc)

    async def resume_saved(self) -> dict:
        if (self.state.get("status") != "paused" or not self.state.get("resume_on_boot")
                or not self.state.get("source_channel") or not self.state.get("destination_channel")):
            return {"ok": False, "message": "No interrupted media import to resume."}
        if self._task and not self._task.done():
            return {"ok": False, "message": "Media import is already active."}
        self._cancel = False
        self._restart_requested = False
        self.state["resume_on_boot"] = False
        self._resume.set()
        self.state["status"] = "running"
        self.state["resume_on_boot"] = False
        self.state["finished_at"] = None
        await self._persist()
        self._task = asyncio.create_task(self._run())
        LOGGER.info("[MediaImport] Resuming interrupted import after restart at message %s", self.state.get("last_message_id"))
        return {"ok": True, "status": self.get_status()}

    async def checkpoint_for_restart(self) -> None:
        if not self._task or self._task.done() or self.state.get("status") not in {"running", "paused"}:
            await self._persist()
            return
        self._restart_requested = True
        #----- An import the user paused stays paused after the restart
        self.state["resume_on_boot"] = self.state.get("status") == "running"
        try:
            from Backend.helper import log_channel
            log_channel.log_task("pause", "Media Import", [("ℹ️", "Reason", "Application restart checkpoint")], emoji="📥")
        except Exception:
            pass
        self._restart_checkpoint.clear()
        self._resume.clear()
        try:
            await asyncio.wait_for(self._restart_checkpoint.wait(), timeout=12)
        except asyncio.TimeoutError:
            LOGGER.warning("[MediaImport] Restart checkpoint timed out; saving last known message ID.")
        await self._persist()

    def pause_for_online(self) -> None:
        if not self._activity_paused and self._task and not self._task.done() and self.state.get("status") == "running":
            try:
                from Backend.helper import log_channel
                log_channel.log_task("pause", "Media Import", [("ℹ️", "Reason", "Viewer online")], emoji="📥")
            except Exception:
                pass
        self._activity_paused = True
        self._activity_gate.clear()

    def resume_after_offline(self) -> None:
        was_paused = self._activity_paused
        self._activity_paused = False
        self._activity_gate.set()
        if was_paused and self._task and not self._task.done() and self.state.get("status") == "running":
            try:
                from Backend.helper import log_channel
                log_channel.log_task("resume", "Media Import", [("⏱️", "Reason", "Five-minute offline window elapsed")], emoji="📥")
            except Exception:
                pass

    def get_status(self) -> dict:
        return {
            **self.state,
            "is_running": self.state["status"] in ("running", "paused"),
            "auto_paused": not self._activity_gate.is_set(),
        }

    async def start(self, source_channel: int, destination_channel: int,
                    start_id: int | None = None, end_id: int | None = None) -> dict:
        if self._task and not self._task.done():
            raise RuntimeError("A media import is already running.")
        normalize = lambda value: str(value).strip().replace("-100", "")
        configured = {normalize(c) for c in SettingsManager.current().manual_channels}
        if normalize(destination_channel) not in configured:
            raise ValueError("Destination must be one of the configured manual-add channels.")
        if (start_id is None) != (end_id is None):
            raise ValueError("Enter both the starting and ending message IDs for a range.")
        if start_id is not None and (start_id < 1 or end_id < start_id):
            raise ValueError("The message range must be positive and in ascending order.")
        self.state = self._blank()
        self.state.update({
            "status": "running", "source_channel": source_channel,
            "destination_channel": destination_channel, "start_id": start_id,
            "end_id": end_id, "started_at": datetime.utcnow().isoformat(),
        })
        self._cancel = False
        self._restart_requested = False
        self._resume.set()
        await self._persist()
        self._task = asyncio.create_task(self._run())
        try:
            from Backend.helper import log_channel
            log_channel.log_task("start", "Media Import", [
                ("📥", "Source", source_channel),
                ("📤", "Destination", destination_channel),
                ("🆔", "Range", f"{start_id}–{end_id}" if start_id is not None else "Full history"),
            ], emoji="📥")
        except Exception:
            pass
        return {"ok": True, "status": self.get_status()}

    async def pause(self) -> dict:
        if self.state["status"] != "running":
            return {"ok": False, "message": "Media import is not running."}
        self._resume.clear()
        self.state["status"] = "paused"
        await self._persist()
        try:
            from Backend.helper import log_channel
            log_channel.log_task("pause", "Media Import", emoji="📥")
        except Exception:
            pass
        return {"ok": True, "status": self.get_status()}

    async def resume(self) -> dict:
        if self.state["status"] != "paused":
            return {"ok": False, "message": "Media import is not paused."}
        self.state["status"] = "running"
        self._resume.set()
        #----- Paused before a restart: there is no task to wake, so start one
        if not self._task or self._task.done():
            self._cancel = False
            self._restart_requested = False
            self._task = asyncio.create_task(self._run())
        await self._persist()
        try:
            from Backend.helper import log_channel
            log_channel.log_task("resume", "Media Import", emoji="📥")
        except Exception:
            pass
        return {"ok": True, "status": self.get_status()}

    async def cancel(self) -> dict:
        if self.state["status"] not in ("running", "paused"):
            return {"ok": False, "message": "No media import is running."}
        self._cancel = True
        self.state["cancel_requested"] = True
        self.state["resume_on_boot"] = False
        #----- Nothing is running after a restart, so close the job here
        if not self._task or self._task.done():
            self.state["status"] = "cancelled"
        self._resume.set()
        self._activity_gate.set()
        await self._persist()
        try:
            from Backend.helper import log_channel
            log_channel.log_task("cancel", "Media Import", emoji="📥")
        except Exception:
            pass
        return {"ok": True, "message": "Stop requested."}

    @staticmethod
    def _stable_id(media_type: str, title: str, year: int) -> int:
        digest = hashlib.sha256(f"{media_type}:{title.casefold()}:{year}".encode()).digest()
        return -(int.from_bytes(digest[:4], "big") % 1_900_000_000 + 1)

    @staticmethod
    def _message_link(chat, message_id: int) -> str:
        username = getattr(chat, "username", None)
        if username:
            return f"https://t.me/{username}/{message_id}"
        raw = str(getattr(chat, "id", "")).replace("-100", "")
        return f"https://t.me/c/{raw}/{message_id}"

    async def _run(self) -> None:
        import Backend.pyrofork.bot as botmod
        from Backend.helper.manual_add import resolve_telegram_message
        from Backend.fastapi.routes.api_routes import manual_add_media_api
        userbot = getattr(botmod, "Userbot", None)
        clients = getattr(botmod, "multi_clients", {}) or {}
        index_client = next(iter(clients.values()), None)
        if userbot is None or index_client is None:
            self.state.update(status="error", finished_at=datetime.utcnow().isoformat())
            self.state["errors"].append("A connected user session and at least one indexing bot are required.")
            return

        source = self.state["source_channel"]
        destination = self.state["destination_channel"]
        start_id, end_id = self.state["start_id"], self.state["end_id"]
        grouped: dict[tuple[str, str, int], tuple[int, int]] = {}
        try:
            source_chat = await userbot.get_chat(source)
            destination_chat = await userbot.get_chat(destination)
            last_seen = self.state.get("last_message_id")
            offset_id = int(last_seen) + 1 if last_seen else ((end_id + 1) if end_id else 0)
            history = userbot.get_chat_history(source, limit=0, offset_id=offset_id)
            async for message in history:
                if self._restart_requested:
                    self.state["status"] = "paused"
                    await self._persist()
                    self._restart_checkpoint.set()
                    await self._resume.wait()
                    self._restart_requested = False
                    self.state["status"] = "running"
                await self._resume.wait()
                await self._activity_gate.wait()
                if self._cancel:
                    break
                if start_id is not None and message.id < start_id:
                    break
                if end_id is not None and message.id > end_id:
                    continue
                self.state["last_message_id"] = int(message.id)
                if not (message.video or message.document):
                    await self._persist()
                    continue
                self.state["scanned"] += 1
                media = message.video or message.document
                raw_name = getattr(media, "file_name", None) or message.caption or f"media_{message.id}"
                parsed = parse_media_name(clean_filename(str(raw_name)))
                title = str(parsed.get("title") or clean_filename(str(raw_name))).strip()
                year = int(parsed.get("year") or (getattr(message, "date", None).year if getattr(message, "date", None) else 0) or 0)
                media_type = "tv" if parsed.get("season") is not None and parsed.get("episode") is not None else "movie"
                self.state["current"] = title

                try:
                    forwarded = await userbot.forward_messages(destination, source, message.id)
                    if isinstance(forwarded, list):
                        forwarded = next((m for m in forwarded if m), None)
                    if not forwarded:
                        raise RuntimeError("Telegram did not return the forwarded message.")
                    self.state["forwarded"] += 1
                    link = self._message_link(destination_chat, forwarded.id)
                    resolved = await resolve_telegram_message(index_client, url=link)
                    quality = str(parsed.get("quality") or resolved.get("quality") or "HD")
                    key = (media_type, title.casefold(), year)
                    existing = grouped.get(key)
                    payload = {
                        "media_type": media_type,
                        "stream": {"url": link, "quality": quality, "name": resolved.get("name") or title},
                    }
                    if existing:
                        payload["tmdb_id"], payload["db_index"] = existing
                    else:
                        synthetic_id = self._stable_id(media_type, title, year)
                        payload["manual_metadata"] = {
                            "tmdb_id": synthetic_id, "imdb_id": f"tg{abs(synthetic_id)}",
                            "title": title, "year": year,
                        }
                    if media_type == "tv":
                        payload.update({
                            "episode_detection": "fixed",
                            "season_number": int(parsed["season"]),
                            "episode_number": int(parsed["episode"]),
                        })
                    result = await manual_add_media_api(payload)
                    if result.get("status") == "success":
                        self.state["indexed"] += 1
                        grouped[key] = (int(result["tmdb_id"]), int(result["db_index"]))
                    else:
                        raise RuntimeError(result.get("message") or "Indexing did not complete.")
                except Exception as exc:
                    self.state["failed"] += 1
                    self.state["errors"].append({
                        "message_id": int(message.id), "name": str(raw_name)[:180],
                        "error": str(exc)[:300],
                    })
                    self.state["errors"] = self.state["errors"][-30:]
                await self._persist()
            self.state["status"] = "cancelled" if self._cancel else "completed"
        except asyncio.CancelledError:
            self.state["status"] = "cancelled"
            raise
        except Exception as exc:
            self.state["status"] = "error"
            self.state["errors"].append({"error": str(exc)[:300]})
            LOGGER.exception("[MediaImport] Import failed")
        finally:
            self.state["current"] = ""
            if self.state.get("status") != "paused":
                self.state["finished_at"] = datetime.utcnow().isoformat()
            if self._activity_paused:
                self._activity_gate.clear()
            else:
                self._activity_gate.set()
            await self._persist()
            if self.state.get("status") in {"completed", "cancelled", "error"}:
                try:
                    from Backend.helper import log_channel
                    event = "cancel" if self.state["status"] == "cancelled" else "finish" if self.state["status"] == "completed" else "error"
                    log_channel.log_task(event, "Media Import", [
                        ("📨", "Forwarded", self.state.get("forwarded", 0)),
                        ("📚", "Indexed", self.state.get("indexed", 0)),
                        ("⚠️", "Failed", self.state.get("failed", 0)),
                    ], emoji="📥")
                except Exception:
                    pass
            LOGGER.info(
                "[MediaImport] %s: scanned=%s forwarded=%s indexed=%s failed=%s last_message_id=%s",
                self.state["status"], self.state["scanned"], self.state["forwarded"],
                self.state["indexed"], self.state["failed"], self.state.get("last_message_id"),
            )


media_import_manager = MediaImportManager()
