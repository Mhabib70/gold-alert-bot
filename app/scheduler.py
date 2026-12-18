"""APScheduler jobs: price cycle, outbox delivery, cleanup, backups and heartbeat."""

from __future__ import annotations

import logging
import sqlite3
import time
from datetime import timedelta
from pathlib import Path

from apscheduler.schedulers.background import BackgroundScheduler

from app.container import Container
from app.domain.enums import EventType
from app.domain.timeutils import utcnow
from app.infrastructure.db import repositories as repo

logger = logging.getLogger(__name__)

PRICE_TICK_SEC = 2
HEARTBEAT_MIN_INTERVAL_SEC = 5


class BotScheduler:
    def __init__(self, container: Container) -> None:
        self._c = container
        self._scheduler = BackgroundScheduler(timezone="UTC")
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._scheduler.add_job(
            self.price_tick,
            "interval",
            seconds=PRICE_TICK_SEC,
            id="price_tick",
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.add_job(
            self.outbox_tick,
            "interval",
            seconds=self._c.env.outbox_worker_interval_sec,
            id="outbox_tick",
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.add_job(
            self.cleanup_tick,
            "interval",
            seconds=self._c.env.cleanup_interval_sec,
            id="cleanup_tick",
            max_instances=1,
            coalesce=True,
        )
        if self._c.env.db_backup_enabled:
            self._scheduler.add_job(
                self.backup_tick,
                "interval",
                seconds=self._c.env.db_backup_interval_sec,
                id="backup_tick",
                max_instances=1,
                coalesce=True,
            )
        self._scheduler.start()
        self._started = True
        self._touch_heartbeat(force=True)
        logger.info("scheduler started")

    def shutdown(self) -> None:
        if self._started:
            self._scheduler.shutdown(wait=False)
            self._started = False
            logger.info("scheduler stopped")

    # ------------------------------------------------------------------ jobs
    def price_tick(self) -> None:
        """Fetch (respecting the live poll interval) and evaluate active alerts."""
        try:
            result = self._c.prices.fetch_and_store()
            if result.fresh and result.ok and result.price is not None:
                self._c.alerts.evaluate_all(result.price, self._c.now())
        except Exception:  # noqa: BLE001 - keep the scheduler alive
            logger.exception("price_tick failed")
        finally:
            self._touch_heartbeat()

    def outbox_tick(self) -> None:
        try:
            self._c.notifier.process_outbox()
        except Exception:  # noqa: BLE001
            logger.exception("outbox_tick failed")
        finally:
            self._touch_heartbeat()

    def cleanup_tick(self) -> None:
        """Delete old event logs, abandoned wizard states and trim price snapshots."""
        try:
            retention_days = int(self._c.settings.get("log_retention_days"))
            now = utcnow()
            cutoff = now - timedelta(days=retention_days)
            conversation_cutoff = now - timedelta(
                seconds=max(int(self._c.env.conversation_timeout_sec) * 2, 3600)
            )
            with self._c.session_factory() as session:
                deleted = repo.delete_old_events(session, cutoff)
                conversations = repo.delete_old_conversations(session, conversation_cutoff)
                pruned = repo.prune_snapshots(session, self._c.env.price_snapshots_keep)
                session.commit()
            if deleted or pruned or conversations:
                self._c.events.log(
                    "cleanup",
                    f"cleanup removed {deleted} old events, {conversations} stale conversations "
                    f"and {pruned} old price snapshots",
                )
        except Exception:  # noqa: BLE001
            logger.exception("cleanup_tick failed")

    def backup_tick(self) -> None:
        """Create a consistent SQLite backup (online backup API) and keep the newest N."""
        if not self._c.env.db_backup_enabled:
            return
        try:
            engine = self._c.engine
            if engine.dialect.name != "sqlite":
                return
            db_file = engine.url.database
            if not db_file or db_file == ":memory:":
                return
            backup_dir = Path(self._c.env.db_backup_dir)
            backup_dir.mkdir(parents=True, exist_ok=True)
            stamp = utcnow().strftime("%Y%m%d-%H%M%S-%f")
            target = backup_dir / f"app-{stamp}.db"
            src = sqlite3.connect(db_file)
            try:
                dst = sqlite3.connect(str(target))
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
            backups = sorted(
                backup_dir.glob("app-*.db"), key=lambda p: p.stat().st_mtime, reverse=True
            )
            removed = 0
            for old in backups[self._c.env.db_backup_keep :]:
                try:
                    old.unlink()
                    removed += 1
                except OSError:
                    logger.warning("could not delete old backup %s", old)
            self._c.events.log(
                EventType.BACKUP_CREATED.value,
                f"database backup created: {target.name}"
                + (f" ({removed} old backups removed)" if removed else ""),
                payload={"path": str(target), "removed": removed},
            )
        except Exception:  # noqa: BLE001
            logger.exception("backup_tick failed")

    # ------------------------------------------------------------------ heartbeat
    def _touch_heartbeat(self, *, force: bool = False) -> None:
        """Write a heartbeat file so Docker/health probes can detect a dead process."""
        raw = (self._c.env.heartbeat_file or "").strip()
        if not raw:
            return
        try:
            path = Path(raw)
            if not force and path.exists() and (time.time() - path.stat().st_mtime) < HEARTBEAT_MIN_INTERVAL_SEC:
                return
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(int(time.time())), encoding="utf-8")
        except OSError:
            logger.debug("could not write heartbeat file %s", raw, exc_info=True)
