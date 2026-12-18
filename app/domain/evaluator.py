"""Pure alert evaluation logic (no I/O, no database access)."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from app.domain.enums import AlertAction, AlertStatus, Direction
from app.domain.models import AlertDecision, AlertSnapshot
from app.domain.pricing import compute_distance_pips


def _is_main_hit(direction: Direction, price: Decimal, target: Decimal) -> bool:
    if direction == Direction.SELL:
        return price >= target
    return price <= target


def evaluate_alert(
    alert: AlertSnapshot,
    price: Decimal,
    pip_size: Decimal,
    now: datetime,
) -> AlertDecision:
    """Decide what should happen to `alert` at `price`.

    Rules:
    * disabled alerts, or alerts already triggered, never produce an event;
    * main hit takes precedence over proximity; when both hold at once only the
      main alert is produced and `proximity_sent_at` is stamped with `now`;
    * proximity is only produced once (status must be pending);
    * distance is `abs(target - price) / pip_size`.
    """
    if not alert.enabled or alert.status in (AlertStatus.DISABLED, AlertStatus.TRIGGERED):
        return AlertDecision(
            action=AlertAction.NONE,
            new_status=alert.status,
            proximity_sent_at=alert.proximity_sent_at,
            triggered_at=alert.triggered_at,
        )

    distance = compute_distance_pips(alert.target_price, price, pip_size)

    if _is_main_hit(alert.direction, price, alert.target_price):
        return AlertDecision(
            action=AlertAction.TRIGGERED,
            new_status=AlertStatus.TRIGGERED,
            proximity_sent_at=alert.proximity_sent_at or now,
            triggered_at=now,
            distance_pips=distance,
        )

    if alert.status == AlertStatus.PENDING and distance <= alert.proximity_pips:
        return AlertDecision(
            action=AlertAction.PROXIMITY,
            new_status=AlertStatus.PROXIMITY_SENT,
            proximity_sent_at=now,
            triggered_at=alert.triggered_at,
            distance_pips=distance,
        )

    return AlertDecision(
        action=AlertAction.NONE,
        new_status=alert.status,
        proximity_sent_at=alert.proximity_sent_at,
        triggered_at=alert.triggered_at,
        distance_pips=distance,
    )
