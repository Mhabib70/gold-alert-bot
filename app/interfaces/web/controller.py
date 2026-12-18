"""Starts/stops the optional web panel server at runtime.

The panel setting can be toggled from the bot or the panel itself; this
controller opens or closes the listening socket immediately (in polling mode).
"""

from __future__ import annotations

import logging
import threading
import time

from app.container import Container
from app.interfaces.web.panel import create_app

logger = logging.getLogger("gold_alert_bot.panel")


class PanelController:
    def __init__(self, container: Container, *, host: str, port: int) -> None:
        self._container = container
        self._host = host
        self._port = port
        self._lock = threading.RLock()
        self._server = None
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    def _desired(self) -> bool:
        return bool(self._container.settings.get("web_panel_enabled"))

    def sync(self) -> None:
        """Bring the server in line with the current `web_panel_enabled` setting."""
        if self._desired():
            self.start()
        else:
            self.stop()

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            import uvicorn

            app = create_app(self._container, webhook_enabled=False, panel_controller=self)
            config = uvicorn.Config(
                app, host=self._host, port=self._port, log_level="warning"
            )
            server = uvicorn.Server(config)
            thread = threading.Thread(target=server.run, name="web-panel", daemon=True)
            thread.start()
            self._server = server
            self._thread = thread
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if server.started:
                logger.info("web panel: http://%s:%s", self._host, self._port)
                return True
            if not thread.is_alive():
                break
            time.sleep(0.05)
        logger.error("web panel failed to start on %s:%s", self._host, self._port)
        self.stop()
        return False

    def stop(self) -> None:
        with self._lock:
            server, thread = self._server, self._thread
            self._server = None
            self._thread = None
        if server is None:
            return
        server.should_exit = True
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        logger.info("web panel stopped")
