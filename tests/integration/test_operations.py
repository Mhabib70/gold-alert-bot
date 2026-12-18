"""Tests for the reliability / operational hardening (no network access)."""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from app.config import Settings
from app.domain.enums import OutboxStatus
from app.infrastructure.db import repositories as repo
from app.infrastructure.db.models import OutboxMessage
from app.infrastructure.db.session import make_engine, run_migrations
from app.infrastructure.instance_lock import InstanceLock, InstanceLockError
from app.main import BotPoller
from app.scheduler import BotScheduler
from tests.conftest import FakeClock, FakeSource, build_test_container, click


def outbox_rows(container) -> list[OutboxMessage]:
    with container.session_factory() as session:
        return list(session.scalars(select(OutboxMessage).order_by(OutboxMessage.id)))


class UnconfiguredSource:
    name = "twelvedata"
    calls = 0

    def is_configured(self) -> bool:
        return False

    def fetch_quote(self, symbol: str = "XAUUSD"):  # pragma: no cover - must not be called
        self.calls += 1
        raise AssertionError("unconfigured source must be skipped")


class BlockingSource(FakeSource):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.started = threading.Event()
        self.release = threading.Event()

    def fetch_quote(self, symbol: str = "XAUUSD"):
        self.started.set()
        self.release.wait(timeout=5)
        return super().fetch_quote(symbol)


# --------------------------------------------------------------------------- database
class TestDatabase:
    def test_sqlite_uses_wal_and_busy_timeout(self, tmp_path):
        engine = make_engine(f"sqlite:///{(tmp_path / 'wal.db').as_posix()}")
        with engine.connect() as conn:
            assert conn.execute(text("PRAGMA journal_mode")).scalar() == "wal"
            assert int(conn.execute(text("PRAGMA busy_timeout")).scalar()) == 5000

    def test_missing_alembic_ini_fails_for_real_database(self, tmp_path):
        engine = make_engine(f"sqlite:///{(tmp_path / 'm.db').as_posix()}")
        with pytest.raises(RuntimeError):
            run_migrations(engine, alembic_ini=tmp_path / "missing.ini")

    def test_memory_sqlite_falls_back_to_create_all(self):
        engine = make_engine("sqlite:///:memory:")
        run_migrations(engine, alembic_ini="definitely-missing.ini")
        from sqlalchemy import inspect

        assert "alerts" in inspect(engine).get_table_names()


# --------------------------------------------------------------------------- price
class TestPriceRobustness:
    def test_single_source_spike_confirmed_by_consistent_second_reading(self, tmp_path):
        clock = FakeClock()
        source = FakeSource("yahoo", "3581.20", clock)
        c = build_test_container(tmp_path, sources={"yahoo": source}, clock=clock)
        assert c.prices.fetch_and_store(force=True).ok

        clock.advance(20)
        source.set_price("4000.00")
        first = c.prices.fetch_and_store(force=True)
        assert first.ok is False
        assert c.prices.get_valid_price()[1] == Decimal("3581.20")

        clock.advance(20)
        second = c.prices.fetch_and_store(force=True)
        assert second.ok is True
        assert second.price == Decimal("4000.00")
        assert c.prices.get_valid_price()[1] == Decimal("4000.00")

    def test_single_source_transient_spike_is_ignored(self, tmp_path):
        clock = FakeClock()
        source = FakeSource("yahoo", "3581.20", clock)
        c = build_test_container(tmp_path, sources={"yahoo": source}, clock=clock)
        assert c.prices.fetch_and_store(force=True).ok

        clock.advance(20)
        source.set_price("4000.00")
        assert c.prices.fetch_and_store(force=True).ok is False

        clock.advance(20)
        source.set_price("3581.30")
        result = c.prices.fetch_and_store(force=True)
        assert result.ok is True
        assert result.price == Decimal("3581.30")

    def test_old_reference_does_not_lock_prices_after_downtime(self, tmp_path):
        clock = FakeClock()
        first_source = FakeSource("yahoo", "3581.20", clock)
        c1 = build_test_container(tmp_path, sources={"yahoo": first_source}, clock=clock)
        assert c1.prices.fetch_and_store(force=True).ok

        # bot was offline for two days and gold moved > 5%
        clock.advance(2 * 86400)
        restarted_source = FakeSource("yahoo", "4000.00", clock)
        c2 = build_test_container(tmp_path, sources={"yahoo": restarted_source}, clock=clock)
        result = c2.prices.fetch_and_store(force=True)
        assert result.ok is True
        assert result.price == Decimal("4000.00")

    def test_unconfigured_sources_are_skipped_and_reported_as_no_sources(self, tmp_path):
        clock = FakeClock()
        source = UnconfiguredSource()
        c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
        result = c.prices.fetch_and_store(force=True)
        assert result.ok is False
        assert result.reason == "no_sources"
        assert source.calls == 0

    def test_slow_fetch_does_not_block_status_readers(self, tmp_path):
        clock = FakeClock()
        source = BlockingSource("twelvedata", "3581.20", clock)
        c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
        worker = threading.Thread(target=lambda: c.prices.fetch_and_store(force=True))
        worker.start()
        assert source.started.wait(timeout=2)
        started = time.monotonic()
        c.prices.status()
        c.prices.get_valid_price()
        elapsed = time.monotonic() - started
        source.release.set()
        worker.join(timeout=5)
        assert elapsed < 0.5


# --------------------------------------------------------------------------- outbox
class TestOutboxHardening:
    def _setup(self, tmp_path, **env):
        clock = FakeClock()
        source = FakeSource("twelvedata", "3581.20", clock)
        c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock, env_overrides=env)
        c.prices.fetch_and_store(force=True)
        c.alerts.create_alert(
            owner_chat_id=555, target_price="3581.40", direction="SELL", proximity_pips="2"
        )
        return c, clock

    def test_stale_sending_row_is_recovered_and_delivered(self, tmp_path):
        c, clock = self._setup(tmp_path)
        with c.session_factory() as session:
            row = session.scalars(select(OutboxMessage)).one()
            row.status = OutboxStatus.SENDING.value
            row.next_attempt_at = clock() - timedelta(seconds=1)
            session.commit()
        clock.advance(5)
        assert c.notifier.process_outbox() == 1
        row = outbox_rows(c)[0]
        assert row.status == OutboxStatus.SENT.value
        assert len(c.bale.proximity_messages(555)) == 1

    def test_retry_failed_requeues_and_delivers(self, tmp_path):
        c, clock = self._setup(tmp_path, outbox_max_attempts=1)
        c.bale.fail_send = True
        c.notifier.process_outbox()
        proximity = [r for r in outbox_rows(c) if r.kind == "proximity"][0]
        assert proximity.status == OutboxStatus.FAILED.value

        assert c.notifier.retry_failed() == 1
        proximity = [r for r in outbox_rows(c) if r.kind == "proximity"][0]
        assert proximity.status == OutboxStatus.QUEUED.value and proximity.attempts == 0
        c.bale.fail_send = False
        assert c.notifier.process_outbox() >= 1
        assert len(c.bale.proximity_messages(555)) == 1

    def test_admin_bot_button_retries_failed_messages(self, tmp_path):
        c, clock = self._setup(tmp_path, outbox_max_attempts=1)
        c.bale.fail_send = True
        c.notifier.process_outbox()
        c.bale.fail_send = False
        click(c, 999, "set:retry_failed")
        assert "دوباره در صف ارسال" in c.bale.edits[-1]["text"]
        proximity = [r for r in outbox_rows(c) if r.kind == "proximity"][0]
        assert proximity.status == OutboxStatus.QUEUED.value


# --------------------------------------------------------------------------- operations
class TestOperations:
    def test_instance_lock_is_exclusive(self, tmp_path):
        path = tmp_path / "app.lock"
        first = InstanceLock(path)
        first.acquire()
        try:
            second = InstanceLock(path)
            with pytest.raises(InstanceLockError):
                second.acquire()
        finally:
            first.release()
        with InstanceLock(path):
            pass

    def test_poll_offset_is_persisted(self, tmp_path):
        clock = FakeClock()
        c = build_test_container(tmp_path, sources={"twelvedata": FakeSource("twelvedata", "3581.20", clock)}, clock=clock)
        poller = BotPoller(c)
        assert poller._load_offset() is None
        poller._save_offset(42)
        assert BotPoller(c)._load_offset() == 42

    def test_backup_tick_creates_valid_backups_and_prunes(self, tmp_path):
        clock = FakeClock()
        source = FakeSource("twelvedata", "3581.20", clock)
        backups = tmp_path / "backups"
        c = build_test_container(
            tmp_path,
            sources={"twelvedata": source},
            clock=clock,
            env_overrides={"db_backup_dir": str(backups), "db_backup_keep": 2},
        )
        c.prices.fetch_and_store(force=True)
        scheduler = BotScheduler(c)
        for _ in range(3):
            scheduler.backup_tick()
        files = sorted(backups.glob("app-*.db"))
        assert len(files) == 2
        conn = sqlite3.connect(str(files[-1]))
        try:
            tables = {row[0] for row in conn.execute("select name from sqlite_master where type='table'")}
        finally:
            conn.close()
        assert {"alerts", "outbox", "price_snapshots"} <= tables

    def test_heartbeat_file_is_written(self, tmp_path):
        clock = FakeClock()
        heartbeat = tmp_path / "heartbeat"
        c = build_test_container(
            tmp_path,
            sources={"twelvedata": FakeSource("twelvedata", "3581.20", clock)},
            clock=clock,
            env_overrides={"heartbeat_file": str(heartbeat)},
        )
        scheduler = BotScheduler(c)
        scheduler.price_tick()
        assert heartbeat.exists()
        assert heartbeat.read_text(encoding="utf-8").strip().isdigit()

    def test_cleanup_removes_stale_conversation_states(self, tmp_path):
        clock = FakeClock()
        c = build_test_container(tmp_path, sources={"twelvedata": FakeSource("twelvedata", "3581.20", clock)}, clock=clock)
        with c.session_factory() as session:
            repo.save_conversation(
                session, 1234, "add_alert", "target_price", {}, clock() - timedelta(days=1)
            )
            session.commit()
        BotScheduler(c).cleanup_tick()
        with c.session_factory() as session:
            assert repo.get_conversation(session, 1234) is None

    def test_admin_chat_ids_validation(self):
        with pytest.raises(Exception):
            Settings(_env_file=None, admin_chat_ids="abc")
        env = Settings(_env_file=None, admin_chat_ids=" 111, 222 ,111 ")
        assert env.admin_ids == [111, 222]
