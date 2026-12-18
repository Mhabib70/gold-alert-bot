"""Entry point: wires the container, starts the scheduler, the Bale update loop
(long polling or webhook) and the optional web panel, and handles graceful shutdown.
"""

from __future__ import annotations

import logging
import signal
import sys
import threading
from pathlib import Path

from app.config import get_settings
from app.container import Container, build_container
from app.domain.enums import EventType
from app.infrastructure.bale.client import BaleApiError
from app.infrastructure.db import repositories as repo
from app.infrastructure.db.session import make_engine, run_migrations
from app.infrastructure.instance_lock import (
    InstanceLock,
    InstanceLockError,
    default_lock_path,
)
from app.infrastructure.logging import configure_logging
from app.scheduler import BotScheduler

logger = logging.getLogger("gold_alert_bot")

POLL_OFFSET_KEY = "runtime.poll_offset"


class BotPoller:
    """Long-polling loop running in a background thread.

    The update offset is persisted in the settings table so a restart does not
    replay already handled updates.
    """

    def __init__(self, container: Container) -> None:
        self._c = container
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()

    def _load_offset(self) -> int | None:
        try:
            with self._c.session_factory() as session:
                row = repo.get_setting_row(session, POLL_OFFSET_KEY)
                return int(row.value) if row is not None else None
        except Exception:  # noqa: BLE001 - a broken offset must never block polling
            logger.warning("could not load persisted poll offset; starting without it")
            return None

    def _save_offset(self, offset: int) -> None:
        try:
            with self._c.session_factory() as session:
                repo.upsert_setting(session, POLL_OFFSET_KEY, str(offset), self._c.now())
                session.commit()
        except Exception:  # noqa: BLE001
            logger.warning("could not persist poll offset")

    def run(self) -> None:
        offset = self._load_offset()
        logger.info("Bale long polling started")
        while not self._stop.is_set():
            try:
                updates = self._c.bale.get_updates(
                    offset=offset, timeout=25, allowed_updates=["message", "callback_query"]
                )
            except BaleApiError as exc:
                logger.warning("getUpdates failed: %s", exc)
                self._stop.wait(3)
                continue
            except Exception:  # noqa: BLE001
                logger.exception("unexpected polling error")
                self._stop.wait(3)
                continue
            if not updates:
                continue
            for update in updates:
                offset = int(update.get("update_id", 0)) + 1
                self._c.router.handle_update(update)
            if offset is not None:
                self._save_offset(offset)


def run() -> int:
    env = get_settings()
    configure_logging(env.log_level, env.log_json)

    if not env.bale_bot_token:
        logger.error("BALE_BOT_TOKEN is not set. Put the bot token in the environment or .env file.")
        return 2
    if not env.admin_ids:
        logger.error("ADMIN_CHAT_IDS is not set. Provide at least one numeric chat id.")
        return 2
    if env.bale_update_mode == "webhook" and not env.bale_webhook_url:
        logger.error("BALE_WEBHOOK_URL is required when BALE_UPDATE_MODE=webhook.")
        return 2
    if env.bale_update_mode == "webhook" and not env.bale_webhook_secret:
        logger.error("BALE_WEBHOOK_SECRET is required in webhook mode (otherwise anyone can post updates).")
        return 2
    if env.web_panel_enabled and not env.web_admin_token:
        logger.error("WEB_PANEL_ENABLED=true requires a non-empty WEB_ADMIN_TOKEN.")
        return 2

    lock_path = (
        Path(env.instance_lock_path)
        if env.instance_lock_path
        else default_lock_path(env.database_url)
    )
    lock = InstanceLock(lock_path)
    try:
        lock.acquire()
    except InstanceLockError as exc:
        logger.error("%s", exc)
        return 2

    try:
        try:
            engine = make_engine(env.database_url)
            run_migrations(engine)
        except Exception as exc:  # noqa: BLE001 - report a clean startup failure
            logger.error("database startup failed: %s", exc)
            return 2
        container = build_container(env, engine=engine)
        container.events.log(
            EventType.SERVICE_STARTED.value,
            "service started",
            payload={"mode": env.bale_update_mode, "web_panel": env.web_panel_enabled},
        )

        stop_event = threading.Event()

        def _handle_signal(signum, _frame):  # noqa: ANN001
            logger.info("signal %s received; shutting down gracefully", signum)
            stop_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle_signal)
            except (ValueError, OSError):
                pass

        scheduler = BotScheduler(container)
        scheduler.start()

        poller: BotPoller | None = None
        polling_thread: threading.Thread | None = None
        web_server = None
        web_thread: threading.Thread | None = None
        panel_controller = None

        try:
            if env.bale_update_mode == "webhook":
                import uvicorn

                from app.interfaces.web.panel import create_app

                try:
                    container.bale.set_webhook(env.bale_webhook_url, env.bale_webhook_secret or None)
                except BaleApiError as exc:
                    logger.error("setWebhook failed: %s", exc)
                    return 2
                app = create_app(container, webhook_enabled=True)
                config = uvicorn.Config(
                    app, host=env.web_panel_host, port=env.web_panel_port, log_level="warning"
                )
                web_server = uvicorn.Server(config)
                web_thread = threading.Thread(target=web_server.run, name="webhook-server", daemon=True)
                web_thread.start()
                logger.info("webhook mode: listening on %s:%s", env.web_panel_host, env.web_panel_port)
            else:
                from app.interfaces.web.controller import PanelController

                panel_controller = PanelController(
                    container, host=env.web_panel_host, port=env.web_panel_port
                )
                container.router.set_panel_sync(panel_controller.sync)
                panel_controller.sync()
                poller = BotPoller(container)
                polling_thread = threading.Thread(target=poller.run, name="bale-poller", daemon=True)
                polling_thread.start()

            while not stop_event.is_set():
                stop_event.wait(0.5)
        finally:
            logger.info("shutting down...")
            if poller is not None:
                poller.stop()
            if polling_thread is not None:
                polling_thread.join(timeout=5)
            if web_server is not None:
                web_server.should_exit = True
            if web_thread is not None:
                web_thread.join(timeout=5)
            if panel_controller is not None:
                panel_controller.stop()
            scheduler.shutdown()
            container.events.log(EventType.SERVICE_STOPPED.value, "service stopped")
            logger.info("service stopped")
        return 0
    finally:
        lock.release()


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
