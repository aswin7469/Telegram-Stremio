import asyncio
import logging
import secrets
from traceback import format_exc

from pyrogram import idle
from starlette.middleware.sessions import SessionMiddleware

from Backend import __version__, db
from Backend.fastapi import server
from Backend.fastapi.main import app
from Backend.helper import subscription_task_manager
from Backend.helper.link_checker import DeadLinkChecker
from Backend.helper.own_bots import reload_helpers, sweep_copies, warm_pools
from Backend.helper.pinger import ping
from Backend.helper.pyro import restart_notification, setup_bot_commands
from Backend.helper.scan_manager import dbcheck_manager, duplicate_manager, low_quality_manager, scan_manager
from Backend.helper.session_auth import get_active_session_string
from Backend.helper.settings_manager import SettingsManager
from Backend.logger import LOGGER
import Backend.pyrofork.bot as botmod
from Backend.pyrofork.bot import StreamBot
from Backend.pyrofork.clients import initialize_clients

loop = asyncio.get_event_loop()


#----- Boot every subsystem then idle the bot
async def start_services():
    try:
        LOGGER.info(f"Initializing Telegram-Stremio v-{__version__}")
        await asyncio.sleep(1.2)

        await db.connect()
        await asyncio.sleep(1.2)

        await SettingsManager.initialize(db)
        from Backend.helper.channel_ingestion import (
            initialize as initialize_channel_ingestion,
            begin_live_ingestion_recovery,
        )
        await initialize_channel_ingestion(db)
        await begin_live_ingestion_recovery()
        app.add_middleware(SessionMiddleware, secret_key=SettingsManager.current().session_secret or secrets.token_hex(32))

        # Bring the dashboard/API online as soon as its database and settings
        # dependencies are ready. Telegram history recovery and resumable work
        # deliberately happen later, after all clients have finished starting.
        LOGGER.info("Initializing Telegram-Stremio Web Server...")
        web_server_task = loop.create_task(server.serve())
        for _ in range(300):
            if server.started:
                break
            if web_server_task.done():
                error = web_server_task.exception()
                raise RuntimeError(f"Web server failed to start: {error}")
            await asyncio.sleep(0.1)
        if not server.started:
            raise TimeoutError("Web server did not become ready within 30 seconds")
        LOGGER.info("Web server is accepting requests; continuing Telegram initialization.")

        await asyncio.sleep(0.5)
        await scan_manager.load(db)
        from Backend.helper.media_import import media_import_manager
        await media_import_manager.load(db)
        dbcheck_manager.bind_db(db)
        duplicate_manager.bind_db(db)
        low_quality_manager.bind_db(db)
        await asyncio.sleep(0.3)

        await db.reload_extra_databases(SettingsManager.current().extra_databases)
        await asyncio.sleep(0.5)

        await StreamBot.start()
        StreamBot.username = StreamBot.me.username
        LOGGER.info(f"Bot Client : [@{StreamBot.username}]")
        await asyncio.sleep(1.2)

        if botmod.Userbot is None:
            stored_session = await get_active_session_string()
            if stored_session:
                botmod.build_userbot(stored_session)
                LOGGER.info("Loaded Userbot session from encrypted storage.")

        if botmod.Userbot is not None:
            await botmod.Userbot.start()
            botmod.Userbot.username = botmod.Userbot.me.username
            LOGGER.info(f"Userbot Client : [@{botmod.Userbot.username}]")
        else:
            LOGGER.info("Userbot not configured — running with StreamBot only.")
        await asyncio.sleep(1.2)

        LOGGER.info("Initializing Multi Clients...")
        await initialize_clients()
        from Backend.fastapi.routes.stream_routes import warm_streamers
        warm_streamers()
        LOGGER.info(f"Helper bots: {await reload_helpers()} active")
        loop.create_task(sweep_copies())
        loop.create_task(warm_pools())
        await asyncio.sleep(2)

        await setup_bot_commands(StreamBot)
        from Backend.helper.ott_radar import start_ott_refresher, start_watchlist_scheduler
        start_watchlist_scheduler(StreamBot)
        start_ott_refresher()
        await asyncio.sleep(2)

        await restart_notification()
        try:
            from Backend.helper import log_channel
            log_channel.log_service_event("online", version=__version__)
        except Exception:
            pass
        loop.create_task(ping())

        link_checker_task = DeadLinkChecker(db, app, check_interval_hours=24)
        loop.create_task(link_checker_task.start())
        from Backend.helper.activity_task_controller import monitor_viewer_activity
        loop.create_task(monitor_viewer_activity(link_checker_task))

        # Keep the low-quality findings fresh like the dead-link checker. This
        # scan is non-destructive; removal remains an explicit dashboard action.
        loop.create_task(low_quality_manager.auto_loop(interval_hours=24))

        await subscription_task_manager.sync(StreamBot)

        # Startup is now complete: the web server is ready, Telegram clients
        # are connected, and command/scheduler setup has finished. Only now
        # replay downtime messages and resume interrupted background tasks.
        from Backend.helper.channel_ingestion import recover_live_ingestion
        if botmod.Userbot is not None:
            await recover_live_ingestion(botmod.Userbot, StreamBot)
        else:
            LOGGER.info(
                "[LiveIngestion] Startup history recovery skipped: a user session is required "
                "for Telegram channel history. Live updates remain enabled through the bot."
            )
        if scan_manager.get_status().get("status") == "paused":
            scan_resume = await scan_manager.resume_interrupted(StreamBot)
            if scan_resume.get("ok"):
                LOGGER.info("[Startup] Resumed interrupted channel scan from saved message ID.")
        import_resume = await media_import_manager.resume_saved()
        if import_resume.get("ok"):
            LOGGER.info("[Startup] Resumed interrupted media import from saved message ID.")

        LOGGER.info("Telegram-Stremio Started Successfully!")
        await idle()
    except Exception:
        LOGGER.error("Error during startup:\n" + format_exc())


#----- Cancel pending tasks and shut clients down
async def stop_services():
    try:
        LOGGER.info("Stopping services...")
        try:
            from Backend.helper import log_channel
            log_channel.log_service_event("offline", version=__version__)
            await log_channel.flush(timeout=3)
            await log_channel.stop()
        except Exception:
            pass

        pending_tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        for task in pending_tasks:
            task.cancel()
        await asyncio.gather(*pending_tasks, return_exceptions=True)

        # Startup can fail before a client finishes initialization. Pyrogram's
        # stop() raises ConnectionError when called on an already terminated client.
        for client_name, client in (("StreamBot", StreamBot), ("Userbot", botmod.Userbot)):
            if client is None or not getattr(client, "is_initialized", False):
                continue
            try:
                await client.stop()
            except ConnectionError:
                LOGGER.info("%s was already terminated; skipping stop.", client_name)
            except Exception:
                LOGGER.warning("Failed to stop %s cleanly:\\n%s", client_name, format_exc())

        await db.disconnect()
        LOGGER.info("Services stopped successfully.")
    except Exception:
        LOGGER.error("Error during shutdown:\n" + format_exc())


if __name__ == '__main__':
    try:
        loop.run_until_complete(start_services())
    except KeyboardInterrupt:
        LOGGER.info('Service Stopping...')
    except Exception:
        LOGGER.error(format_exc())
    finally:
        loop.run_until_complete(stop_services())
        loop.stop()
        logging.shutdown()
