"""Integration tests for AlertService: validation, limits, ownership, editing, concurrency."""

from __future__ import annotations

import threading
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.application.errors import LimitExceededError, NotFoundError, ValidationError
from app.domain.enums import AlertStatus
from app.infrastructure.db.models import Alert, OutboxMessage
from tests.conftest import FakeClock, FakeSource, build_test_container


def outbox_rows(container) -> list[OutboxMessage]:
    with container.session_factory() as session:
        return list(session.scalars(select(OutboxMessage).order_by(OutboxMessage.id)))


def setup(tmp_path, price="3581.20", **env):
    clock = FakeClock()
    source = FakeSource("twelvedata", price, clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock, env_overrides=env)
    c.prices.fetch_and_store(force=True)
    return c, clock, source


class TestCreateValidation:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"target_price": "-5", "direction": "SELL"},
            {"target_price": "50", "direction": "SELL"},
            {"target_price": "20000", "direction": "SELL"},
            {"target_price": "abc", "direction": "SELL"},
            {"target_price": "3581.40", "direction": "HOLD"},
            {"target_price": "3581.40", "direction": "SELL", "proximity_pips": "0"},
            {"target_price": "3581.40", "direction": "SELL", "proximity_pips": "1001"},
            {"target_price": "3581.40", "direction": "SELL", "main_title": "x" * 101},
            {"target_price": "3581.40", "direction": "SELL", "sub_title": "x" * 101},
        ],
    )
    def test_invalid_inputs_are_rejected(self, tmp_path, kwargs):
        c, _clock, _source = setup(tmp_path)
        with pytest.raises(ValidationError):
            c.alerts.create_alert(owner_chat_id=111, **kwargs)
        with c.session_factory() as session:
            assert list(session.scalars(select(Alert))) == []

    def test_persian_digits_and_comma_are_accepted(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        alert = c.alerts.create_alert(
            owner_chat_id=111, target_price="۳۵۸۱٫۴۰", direction="فروش", proximity_pips="۲"
        )
        assert Decimal(str(alert.target_price)) == Decimal("3581.40")
        assert alert.direction == "SELL"
        assert Decimal(str(alert.proximity_pips)) == Decimal("2")

    def test_default_proximity_from_settings(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        alert = c.alerts.create_alert(owner_chat_id=111, target_price="3590", direction="SELL")
        assert Decimal(str(alert.proximity_pips)) == Decimal("10")

    def test_active_alert_limit(self, tmp_path):
        c, _clock, _source = setup(tmp_path, max_alerts_per_user=1)
        c.alerts.create_alert(owner_chat_id=111, target_price="3590", direction="SELL")
        with pytest.raises(LimitExceededError):
            c.alerts.create_alert(owner_chat_id=111, target_price="3591", direction="SELL")
        # another user is not affected
        c.alerts.create_alert(owner_chat_id=222, target_price="3591", direction="SELL")
        # disabled alerts do not count towards the limit
        c.alerts.create_alert(owner_chat_id=111, target_price="3592", direction="SELL", enabled=False)


class TestOwnership:
    def test_other_user_cannot_view_edit_toggle_or_delete(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        alert = c.alerts.create_alert(owner_chat_id=111, target_price="3590", direction="SELL")
        with pytest.raises(NotFoundError):
            c.alerts.get_alert_for(alert.id, 222)
        with pytest.raises(NotFoundError):
            c.alerts.update_alert(alert.id, actor_chat_id=222, target_price="3595")
        with pytest.raises(NotFoundError):
            c.alerts.toggle_alert(alert.id, actor_chat_id=222, enabled=False)
        with pytest.raises(NotFoundError):
            c.alerts.delete_alert(alert.id, actor_chat_id=222)
        assert c.alerts.get_alert(alert.id) is not None

    def test_admin_can_manage_any_alert(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        alert = c.alerts.create_alert(owner_chat_id=111, target_price="3590", direction="SELL")
        assert c.alerts.get_alert_for(alert.id, 999, is_admin=True).id == alert.id
        updated = c.alerts.update_alert(alert.id, actor_chat_id=999, is_admin=True, target_price="3595")
        assert Decimal(str(updated.target_price)) == Decimal("3595.00")
        c.alerts.delete_alert(alert.id, actor_chat_id=999, is_admin=True)
        assert c.alerts.get_alert(alert.id) is None

    def test_list_is_scoped_to_owner(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        for _ in range(6):
            c.alerts.create_alert(owner_chat_id=111, target_price="3590", direction="SELL")
        c.alerts.create_alert(owner_chat_id=222, target_price="3590", direction="SELL")
        page = c.alerts.list_alerts(111, page=0)
        assert page.total == 6 and len(page.items) == 5
        assert page.pages == 2 and page.has_next and not page.has_prev
        page2 = c.alerts.list_alerts(111, page=1)
        assert len(page2.items) == 1 and page2.has_prev and not page2.has_next
        assert all(item.owner_chat_id == 111 for item in page.items + page2.items)
        assert c.alerts.list_all_alerts(page=0).total == 7


class TestEditingAndToggle:
    def test_update_resets_status_and_reevaluates(self, tmp_path):
        c, _clock, _source = setup(tmp_path, price="3581.20")
        alert = c.alerts.create_alert(owner_chat_id=111, target_price="3581.40", direction="SELL", proximity_pips="2")
        assert alert.status == AlertStatus.PROXIMITY_SENT.value
        assert len(outbox_rows(c)) == 1

        updated = c.alerts.update_alert(alert.id, actor_chat_id=111, target_price="3581.30")
        assert updated.status == AlertStatus.PROXIMITY_SENT.value  # reset then immediately re-evaluated
        assert Decimal(str(updated.target_price)) == Decimal("3581.30")
        assert len(outbox_rows(c)) == 2

    def test_update_of_triggered_alert_does_not_reevaluate_until_reenabled(self, tmp_path):
        c, _clock, source = setup(tmp_path, price="3581.50")
        alert = c.alerts.create_alert(owner_chat_id=111, target_price="3581.40", direction="SELL", proximity_pips="2")
        assert alert.status == AlertStatus.TRIGGERED.value
        assert len(outbox_rows(c)) == 1

        updated = c.alerts.update_alert(alert.id, actor_chat_id=111, target_price="3582.00")
        assert updated.status == AlertStatus.TRIGGERED.value
        assert len(outbox_rows(c)) == 1

        # explicit re-activation resets state and evaluates against the new target
        reactivated = c.alerts.toggle_alert(alert.id, actor_chat_id=111, enabled=True)
        assert reactivated.status == AlertStatus.PENDING.value
        assert reactivated.triggered_at is None
        assert reactivated.proximity_sent_at is None
        assert len(outbox_rows(c)) == 1  # price 3581.50 is 5 pips from 3582.00 -> outside 2 pip zone

    def test_disable_and_enable(self, tmp_path):
        c, _clock, _source = setup(tmp_path, price="3570.00")
        alert = c.alerts.create_alert(owner_chat_id=111, target_price="3581.40", direction="SELL", proximity_pips="2")
        assert alert.status == AlertStatus.PENDING.value
        disabled = c.alerts.toggle_alert(alert.id, actor_chat_id=111, enabled=False)
        assert disabled.status == AlertStatus.DISABLED.value
        assert disabled.enabled is False
        enabled = c.alerts.toggle_alert(alert.id, actor_chat_id=111, enabled=True)
        assert enabled.status == AlertStatus.PENDING.value
        assert enabled.enabled is True

    def test_delete_removes_alert(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        alert = c.alerts.create_alert(owner_chat_id=111, target_price="3590", direction="SELL")
        c.alerts.delete_alert(alert.id, actor_chat_id=111)
        assert c.alerts.get_alert(alert.id) is None

    def test_unknown_field_is_rejected(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        alert = c.alerts.create_alert(owner_chat_id=111, target_price="3590", direction="SELL")
        with pytest.raises(ValidationError):
            c.alerts.update_alert(alert.id, actor_chat_id=111, owner_chat_id=222)


class TestConcurrentCreation:
    def test_two_users_creating_alerts_concurrently(self, tmp_path):
        c, _clock, _source = setup(tmp_path, price="3600.00")
        barrier = threading.Barrier(2)
        results: dict[int, int] = {}
        errors: list[Exception] = []

        def worker(chat_id: int, target: str) -> None:
            try:
                barrier.wait(timeout=5)
                alert = c.alerts.create_alert(
                    owner_chat_id=chat_id,
                    target_price=target,
                    direction="SELL",
                    proximity_pips="2",
                    main_title=f"user-{chat_id}",
                )
                results[chat_id] = alert.id
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(111, "3610.00")),
            threading.Thread(target=worker, args=(222, "3620.00")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        assert errors == []
        assert len(results) == 2 and len(set(results.values())) == 2

        first = c.alerts.get_alert(results[111])
        second = c.alerts.get_alert(results[222])
        assert first.owner_chat_id == 111 and Decimal(str(first.target_price)) == Decimal("3610.00")
        assert first.main_title == "user-111"
        assert second.owner_chat_id == 222 and Decimal(str(second.target_price)) == Decimal("3620.00")
        assert second.main_title == "user-222"
