"""Migration tests: alembic upgrade head builds the full schema and is idempotent."""

from __future__ import annotations

from sqlalchemy import inspect

from app.infrastructure.db.session import make_engine, run_migrations
from tests.conftest import FakeClock, FakeSource, build_test_container


def test_run_migrations_creates_all_tables(tmp_path):
    engine = make_engine(f"sqlite:///{(tmp_path / 'mig.db').as_posix()}")
    run_migrations(engine)
    tables = set(inspect(engine).get_table_names())
    assert {
        "alerts",
        "price_snapshots",
        "outbox",
        "settings",
        "admins",
        "event_logs",
        "conversation_states",
        "alembic_version",
    } <= tables
    # running again is a no-op
    run_migrations(engine)
    assert set(inspect(engine).get_table_names()) == tables

    index_names = {idx["name"] for idx in inspect(engine).get_indexes("alerts")}
    assert {"ix_alerts_status_enabled", "ix_alerts_owner_chat_id"} <= index_names


def test_application_works_on_migrated_database(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3581.20", clock)
    c = build_test_container(
        tmp_path,
        sources={"twelvedata": source},
        clock=clock,
        create_tables=False,
    )
    run_migrations(c.engine)
    c.prices.fetch_and_store(force=True)
    alert = c.alerts.create_alert(
        owner_chat_id=111, target_price="3581.40", direction="SELL", proximity_pips="2"
    )
    assert alert.status == "proximity_sent"
    assert c.notifier.process_outbox() == 1
    assert len(c.bale.proximity_messages(111)) == 1
