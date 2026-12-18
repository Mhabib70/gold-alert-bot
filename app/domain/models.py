"""Pure domain models (dataclasses) used by the evaluator and pricing logic."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from app.domain.enums import AlertAction, AlertStatus, Direction


@dataclass(frozen=True)
class PriceQuote:
    """A single quote returned by a price source adapter."""

    source: str
    symbol: str
    timestamp: datetime
    bid: Decimal | None = None
    ask: Decimal | None = None
    mid: Decimal | None = None
    last: Decimal | None = None

    @classmethod
    def from_values(
        cls,
        *,
        source: str,
        symbol: str,
        timestamp: datetime,
        bid: Decimal | None = None,
        ask: Decimal | None = None,
        last: Decimal | None = None,
        mid: Decimal | None = None,
    ) -> "PriceQuote":
        """Build a quote and derive `mid` from bid/ask when it is not provided."""
        if mid is None and bid is not None and ask is not None:
            mid = (bid + ask) / Decimal("2")
        return cls(
            source=source,
            symbol=symbol,
            timestamp=timestamp,
            bid=bid,
            ask=ask,
            mid=mid,
            last=last,
        )


@dataclass(frozen=True)
class AlertSnapshot:
    """Detached view of an alert, sufficient for pure evaluation."""

    target_price: Decimal
    direction: Direction
    proximity_pips: Decimal
    status: AlertStatus
    enabled: bool
    proximity_sent_at: datetime | None = None
    triggered_at: datetime | None = None


@dataclass(frozen=True)
class AlertDecision:
    """Result of evaluating one alert against one price."""

    action: AlertAction
    new_status: AlertStatus
    proximity_sent_at: datetime | None
    triggered_at: datetime | None
    distance_pips: Decimal | None = None

    @property
    def is_noop(self) -> bool:
        return self.action == AlertAction.NONE


NOOP = AlertDecision(
    action=AlertAction.NONE,
    new_status=AlertStatus.PENDING,
    proximity_sent_at=None,
    triggered_at=None,
)
