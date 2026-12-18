"""Integration tests for the transactional outbox (retries, backoff, failure)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from app.domain.enums import OutboxStatus
from app.infrastructure.db.models import OutboxMessage
from tests.conftest import FakeClock, FakeSource, build_test_container


def outbox_rows(container) -> list[OutboxMessage]:
    with container.session_factory() as session:
        return list(session.scalars(select(OutboxMessage).order_by(OutboxMessage.id)))


def setup_alert(tmp_path, *, clock=None, env_overrides=None):
    clock = clock or FakeClock()
    source = FakeSource("twelvedata", "3581.20", clock)
    c = build_test_container(
        tmp_path, sources={"twelvedata": source}, clock=clock, env_overrides=env_overrides or {}
    )
    c.prices.fetch_and_store(force=True)
    alert = c.alerts.create_alert(
        owner_chat_id=555, target_price="3581.40", direction="SELL", proximity_pips="2"
    )
    return c, clock, source, alert


class TestOutbox:
    def test_queued_message_is_delivered(self, tmp_path):
        c, clock, _source, alert = setup_alert(tmp_path)
        rows = outbox_rows(c)
        assert len(rows) == 1
        assert rows[0].status == OutboxStatus.QUEUED.value
        assert rows[0].kind == "proximity"
        assert rows[0].alert_id == alert.id

        handled = c.notifier.process_outbox()
        assert handled == 1
        rows = outbox_rows(c)
        assert rows[0].status == OutboxStatus.SENT.value
        assert rows[0].attempts == 1
        assert rows[0].sent_at == clock()
        assert len(c.bale.proximity_messages(555)) == 1

        # processing again does not resend
        assert c.notifier.process_outbox() == 0
        assert len(c.bale.proximity_messages(555)) == 1

    def test_failure_retries_with_exponential_backoff(self, tmp_path):
        c, clock, _source, _alert = setup_alert(tmp_path)
        c.bale.fail_send = True

        assert c.notifier.process_outbox() == 1
        row = outbox_rows(c)[0]
        assert row.status == OutboxStatus.QUEUED.value
        assert row.attempts == 1
        assert row.last_error and "simulated" in row.last_error
        assert row.next_attempt_at == clock() + timedelta(seconds=5)

        # not due yet -> nothing happens
        assert c.notifier.process_outbox() == 0

        clock.advance(5)
        assert c.notifier.process_outbox() == 1
        row = outbox_rows(c)[0]
        assert row.attempts == 2
        assert row.next_attempt_at == clock() + timedelta(seconds=10)

        # delivery succeeds on the third attempt, exactly once
        clock.advance(10)
        c.bale.fail_send = False
        assert c.notifier.process_outbox() == 1
        row = outbox_rows(c)[0]
        assert row.status == OutboxStatus.SENT.value
        assert row.attempts == 3
        assert len(c.bale.proximity_messages(555)) == 1

    def test_max_attempts_marks_failed_and_notifies_admin(self, tmp_path):
        c, clock, _source, _alert = setup_alert(tmp_path, env_overrides={"outbox_max_attempts": 2})
        c.bale.fail_send = True
        c.notifier.process_outbox()  # attempt 1
        clock.advance(5)
        c.notifier.process_outbox()  # attempt 2 -> failed

        rows = outbox_rows(c)
        alert_rows = [r for r in rows if r.kind == "proximity"]
        notice_rows = [r for r in rows if r.kind == "admin_notice"]
        assert alert_rows[0].status == OutboxStatus.FAILED.value
        assert alert_rows[0].attempts == 2
        assert len(notice_rows) == 1 and notice_rows[0].chat_id == 999

        c.bale.fail_send = False
        c.notifier.process_outbox()
        assert len(c.bale.sent) == 1
        assert "ناموفق" in c.bale.sent[0]["text"]
        assert c.bale.sent[0]["chat_id"] == 999

    def test_sent_message_is_not_sent_twice_after_restart(self, tmp_path):
        c, clock, _source, _alert = setup_alert(tmp_path)
        assert c.notifier.process_outbox() == 1
        # "restart": a brand-new container on the same database
        restarted = build_test_container(
            tmp_path, sources={"twelvedata": FakeSource("twelvedata", "3581.20", clock)}, clock=clock
        )
        assert restarted.notifier.process_outbox() == 0
        assert restarted.bale.sent == []
        # evaluating again at the same price does not create a new alert message
        restarted.alerts.evaluate_all(Decimal("3581.20"), clock())
        assert len(outbox_rows(restarted)) == 1
