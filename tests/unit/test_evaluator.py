"""Unit tests for the pure alert evaluator (all boundary cases for SELL and BUY)."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from app.domain.enums import AlertAction, AlertStatus, Direction
from app.domain.evaluator import evaluate_alert
from app.domain.models import AlertSnapshot

NOW = datetime(2026, 12, 17, 10, 0, 0, tzinfo=timezone.utc)
PIP = Decimal("0.10")


def snapshot(
    *,
    target: str = "3581.40",
    direction: Direction = Direction.SELL,
    pips: str = "2",
    status: AlertStatus = AlertStatus.PENDING,
    enabled: bool = True,
    proximity_sent_at=None,
    triggered_at=None,
) -> AlertSnapshot:
    return AlertSnapshot(
        target_price=Decimal(target),
        direction=direction,
        proximity_pips=Decimal(pips),
        status=status,
        enabled=enabled,
        proximity_sent_at=proximity_sent_at,
        triggered_at=triggered_at,
    )


def evaluate(alert: AlertSnapshot, price: str):
    return evaluate_alert(alert, Decimal(price), PIP, NOW)


class TestSellRules:
    def test_proximity_at_exact_boundary(self):
        decision = evaluate(snapshot(), "3581.20")
        assert decision.action == AlertAction.PROXIMITY
        assert decision.new_status == AlertStatus.PROXIMITY_SENT
        assert decision.proximity_sent_at == NOW
        assert decision.triggered_at is None
        assert decision.distance_pips == Decimal("2.0")

    def test_proximity_inside_zone(self):
        decision = evaluate(snapshot(), "3581.35")
        assert decision.action == AlertAction.PROXIMITY
        assert decision.distance_pips == Decimal("0.5")

    def test_one_pip_further_is_noop(self):
        decision = evaluate(snapshot(), "3581.10")
        assert decision.action == AlertAction.NONE
        assert decision.new_status == AlertStatus.PENDING
        assert decision.distance_pips == Decimal("3.0")

    def test_main_hit_at_exact_target(self):
        decision = evaluate(snapshot(), "3581.40")
        assert decision.action == AlertAction.TRIGGERED
        assert decision.new_status == AlertStatus.TRIGGERED
        assert decision.triggered_at == NOW
        assert decision.proximity_sent_at == NOW

    def test_main_hit_above_target(self):
        decision = evaluate(snapshot(), "3581.50")
        assert decision.action == AlertAction.TRIGGERED

    def test_main_hit_when_both_conditions_hold_only_main(self):
        decision = evaluate(snapshot(pips="50"), "3581.40")
        assert decision.action == AlertAction.TRIGGERED
        assert decision.proximity_sent_at == NOW

    def test_main_hit_after_proximity_keeps_original_proximity_time(self):
        sent_at = datetime(2026, 12, 17, 9, 50, tzinfo=timezone.utc)
        decision = evaluate(snapshot(status=AlertStatus.PROXIMITY_SENT, proximity_sent_at=sent_at), "3581.40")
        assert decision.action == AlertAction.TRIGGERED
        assert decision.proximity_sent_at == sent_at
        assert decision.triggered_at == NOW

    def test_proximity_is_never_sent_twice(self):
        decision = evaluate(snapshot(status=AlertStatus.PROXIMITY_SENT), "3581.20")
        assert decision.action == AlertAction.NONE
        assert decision.new_status == AlertStatus.PROXIMITY_SENT

    def test_triggered_alert_never_fires_again(self):
        for price in ("3581.40", "3600.00", "3500.00", "3581.20"):
            decision = evaluate(snapshot(status=AlertStatus.TRIGGERED), price)
            assert decision.action == AlertAction.NONE
            assert decision.new_status == AlertStatus.TRIGGERED


class TestBuyRules:
    def test_buy_proximity_at_boundary(self):
        # pip size 0.10 -> 0.50 USD away from target is exactly 5 pips
        decision = evaluate(snapshot(target="3500", direction=Direction.BUY, pips="5"), "3500.50")
        assert decision.action == AlertAction.PROXIMITY
        assert decision.distance_pips == Decimal("5.0")

    def test_buy_one_pip_beyond_proximity_is_noop(self):
        decision = evaluate(snapshot(target="3500", direction=Direction.BUY, pips="5"), "3500.60")
        assert decision.action == AlertAction.NONE
        assert decision.distance_pips == Decimal("6.0")

    def test_buy_main_at_exact_target(self):
        decision = evaluate(snapshot(target="3500", direction=Direction.BUY, pips="5"), "3500")
        assert decision.action == AlertAction.TRIGGERED
        assert decision.proximity_sent_at == NOW

    def test_buy_main_below_target(self):
        decision = evaluate(snapshot(target="3500", direction=Direction.BUY, pips="5"), "3499")
        assert decision.action == AlertAction.TRIGGERED

    def test_buy_proximity_sent_then_main(self):
        alert = snapshot(target="3500", direction=Direction.BUY, pips="5", status=AlertStatus.PROXIMITY_SENT)
        assert evaluate(alert, "3502").action == AlertAction.NONE
        assert evaluate(alert, "3499").action == AlertAction.TRIGGERED


class TestGuards:
    def test_disabled_alert_never_fires(self):
        alert = snapshot(enabled=False, status=AlertStatus.DISABLED)
        assert evaluate(alert, "3600").action == AlertAction.NONE

    def test_status_disabled_with_enabled_flag_never_fires(self):
        alert = snapshot(enabled=True, status=AlertStatus.DISABLED)
        assert evaluate(alert, "3600").action == AlertAction.NONE

    def test_enabled_false_with_pending_status_never_fires(self):
        alert = snapshot(enabled=False, status=AlertStatus.PENDING)
        assert evaluate(alert, "3581.20").action == AlertAction.NONE

    def test_noop_keeps_original_fields(self):
        alert = snapshot()
        decision = evaluate(alert, "3500")
        assert decision.action == AlertAction.NONE
        assert decision.new_status == AlertStatus.PENDING
        assert decision.proximity_sent_at is None
        assert decision.triggered_at is None
