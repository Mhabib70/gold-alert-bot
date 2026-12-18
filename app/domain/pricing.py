"""Pricing helpers: pip distance, number formatting and quote validation.

All functions here are pure and do not perform any I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.domain.models import PriceQuote
from app.domain.timeutils import ensure_utc

PRICE_QUANT = Decimal("0.01")
DISTANCE_QUANT = Decimal("0.1")
HUNDRED = Decimal("100")


def to_decimal(value: object) -> Decimal | None:
    """Best-effort conversion of user/API input to Decimal (None when impossible)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError):
        return None
    return result if result.is_finite() else None


def compute_distance_pips(target_price: Decimal, price: Decimal, pip_size: Decimal) -> Decimal:
    """Return `abs(target - price) / pip_size` rounded to one decimal place."""
    if pip_size <= 0:
        raise ValueError("pip_size must be positive")
    raw = abs(Decimal(target_price) - Decimal(price)) / Decimal(pip_size)
    return raw.quantize(DISTANCE_QUANT, rounding=ROUND_HALF_UP)


def format_price(value: Decimal | None) -> str:
    """Format a price with exactly two decimals, English digits."""
    if value is None:
        return "-"
    return f"{Decimal(value).quantize(PRICE_QUANT, rounding=ROUND_HALF_UP):.2f}"


def format_distance(value: Decimal | None) -> str:
    """Format a pip distance with at most one decimal and no trailing zeros."""
    if value is None:
        return "-"
    quantized = Decimal(value).quantize(DISTANCE_QUANT, rounding=ROUND_HALF_UP)
    return format(quantized.normalize(), "f")


@dataclass(frozen=True)
class QuoteValidation:
    """Outcome of validating a quote."""

    valid: bool
    reason: str = ""
    price: Decimal | None = None
    spike_suspected: bool = False
    stale: bool = False


def select_price(quote: PriceQuote, price_field: str) -> Decimal | None:
    """Pick the base price according to PRICE_FIELD, falling back when needed."""
    if price_field == "mid":
        if quote.mid is not None:
            return quote.mid
        if quote.bid is not None and quote.ask is not None:
            return (quote.bid + quote.ask) / Decimal("2")
        return quote.last
    # "last"
    if quote.last is not None:
        return quote.last
    if quote.mid is not None:
        return quote.mid
    if quote.bid is not None and quote.ask is not None:
        return (quote.bid + quote.ask) / Decimal("2")
    return None


def validate_quote(
    quote: PriceQuote,
    *,
    now: datetime,
    stale_after_sec: int,
    min_price: Decimal,
    max_price: Decimal,
    price_field: str = "mid",
    reference_price: Decimal | None = None,
    spike_threshold_pct: Decimal = Decimal("5"),
) -> QuoteValidation:
    """Validate a quote.

    Checks: positive bid/ask, non-inverted bid/ask, timestamp freshness, price
    range and (optionally) abnormal move against the last valid price.
    """
    if quote.bid is not None and quote.bid <= 0:
        return QuoteValidation(False, "bid must be positive")
    if quote.ask is not None and quote.ask <= 0:
        return QuoteValidation(False, "ask must be positive")
    if quote.bid is not None and quote.ask is not None and quote.ask < quote.bid:
        return QuoteValidation(False, "bid/ask inverted")

    if quote.timestamp is None:
        return QuoteValidation(False, "missing timestamp")

    age = (ensure_utc(now) - ensure_utc(quote.timestamp)).total_seconds()
    if age > stale_after_sec:
        return QuoteValidation(False, "stale price", stale=True)

    price = select_price(quote, price_field)
    if price is None:
        return QuoteValidation(False, "no price available")
    if price <= 0:
        return QuoteValidation(False, "price must be positive")
    if price < min_price or price > max_price:
        return QuoteValidation(False, "price out of range")

    if reference_price is not None and reference_price > 0:
        change_pct = abs(price - reference_price) / reference_price * HUNDRED
        if change_pct > spike_threshold_pct:
            return QuoteValidation(
                False, "abnormal price move", price=price, spike_suspected=True
            )

    return QuoteValidation(True, "", price=price)
