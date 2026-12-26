"""Pause maintenance work while viewers are online; resume after five idle minutes."""
from __future__ import annotations

import asyncio
import time


async def monitor_viewer_activity(link_checker, poll_seconds: int = 15, offline_grace_seconds: int = 300) -> None:
    from Backend.helper.analytics import get_activity_overview
    from Backend.helper.auto_catalog import set_catalog_sync_paused
    from Backend.helper.media_import import media_import_manager
    from Backend.helper.scan_manager import low_quality_manager, scan_manager
    from Backend.helper import media_export
    from Backend.logger import LOGGER

    paused = False
    offline_since = None

    def pause_all() -> None:
        try:
            from Backend.helper import log_channel
            log_channel.log_task("pause", "Maintenance Tasks", [
                ("👥", "Online viewers", online_count),
                ("ℹ️", "Reason", "Automatic pause while a viewer is online"),
            ], emoji="⏸️")
        except Exception:
            pass
        scan_manager.pause_for_online()
        low_quality_manager.pause_for_online()
        media_import_manager.pause_for_online()
        media_export.set_activity_paused(True)
        link_checker.pause_for_online()
        set_catalog_sync_paused(True)

    def resume_all() -> None:
        try:
            from Backend.helper import log_channel
            log_channel.log_task("resume", "Maintenance Tasks", [
                ("⏱️", "Offline grace", f"{offline_grace_seconds // 60} minutes"),
            ], emoji="▶️")
        except Exception:
            pass
        scan_manager.resume_after_offline()
        low_quality_manager.resume_after_offline()
        media_import_manager.resume_after_offline()
        media_export.set_activity_paused(False)
        link_checker.resume_after_offline()
        set_catalog_sync_paused(False)

    while True:
        try:
            from Backend.helper.settings_manager import SettingsManager
            enabled = SettingsManager.current().pause_tasks_when_users_online
            if not enabled:
                if paused:
                    resume_all()
                    paused = False
                    offline_since = None
                await asyncio.sleep(max(5, int(poll_seconds)))
                continue
            overview = await get_activity_overview(page=1, per_page=1)
            online_count = int(overview.get("online_count") or 0)
            if online_count > 0:
                offline_since = None
                if not paused:
                    pause_all()
                    paused = True
                    LOGGER.info("[ActivityPause] Paused maintenance tasks while %s viewer(s) are online.", online_count)
            elif paused:
                if offline_since is None:
                    offline_since = time.monotonic()
                elif time.monotonic() - offline_since >= offline_grace_seconds:
                    resume_all()
                    paused = False
                    offline_since = None
                    LOGGER.info("[ActivityPause] Resumed maintenance tasks after five minutes without online viewers.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Do not resume tasks on a failed activity lookup; preserve the last safe state.
            LOGGER.warning("[ActivityPause] Viewer activity check failed: %s", exc)
        await asyncio.sleep(max(5, int(poll_seconds)))
