"""Unit tests for pure pricing helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.domain.models import PriceQuote
from app.domain.pricing import (
    compute_distance_pips,
    format_distance,
    format_price,
    select_price,
    validate_quote,
)

NOW = datetime(2026, 12, 17, 10, 0, 0, tzinfo=timezone.utc)


def make_quote(**overrides) -> PriceQuote:
    values = dict(
        source="test",
        symbol="XAUUSD",
        timestamp=NOW,
        bid=Decimal("3581.10"),
        ask=Decimal("3581.30"),
        last=Decimal("3581.20"),
    )
    values.update(overrides)
    return PriceQuote.from_values(**values)


def validate(quote: PriceQuote, **overrides):
    params = dict(
        now=NOW,
        stale_after_sec=60,
        min_price=Decimal("100"),
        max_price=Decimal("10000"),
        price_field="mid",
        reference_price=None,
        spike_threshold_pct=Decimal("5"),
    )
    params.update(overrides)
    return validate_quote(quote, **params)


class TestDistanceAndFormatting:
    def test_distance_020_is_two_pips(self):
        assert compute_distance_pips(Decimal("3581.40"), Decimal("3581.20"), Decimal("0.10")) == Decimal("2.0")

    def test_distance_rounds_to_one_decimal(self):
        assert compute_distance_pips(Decimal("3581.425"), Decimal("3581.20"), Decimal("0.10")) == Decimal("2.3")

    def test_distance_zero_at_target(self):
        assert compute_distance_pips(Decimal("3500"), Decimal("3500"), Decimal("0.10")) == Decimal("0.0")

    def test_invalid_pip_size(self):
        with pytest.raises(ValueError):
            compute_distance_pips(Decimal("3500"), Decimal("3501"), Decimal("0"))

    def test_format_distance_strips_trailing_zeros(self):
        assert format_distance(Decimal("2.0")) == "2"
        assert format_distance(Decimal("2.5")) == "2.5"
        assert format_distance(Decimal("20")) == "20"
        assert format_distance(Decimal("0.0")) == "0"
        assert format_distance(None) == "-"

    def test_format_price_two_decimals(self):
        assert format_price(Decimal("3581.2")) == "3581.20"
        assert format_price(Decimal("3710.25")) == "3710.25"
        assert format_price(Decimal("3500")) == "3500.00"
        assert format_price(None) == "-"

    def test_mid_is_derived_from_bid_ask(self):
        quote = make_quote(bid=Decimal("3581.00"), ask=Decimal("3581.40"), last=Decimal("9999"))
        assert quote.mid == Decimal("3581.20")


class TestSelectPrice:
    def test_mid_preferred(self):
        quote = make_quote(bid=Decimal("3580"), ask=Decimal("3582"), last=Decimal("3590"))
        assert select_price(quote, "mid") == Decimal("3581.0")

    def test_falls_back_to_last_when_mid_missing(self):
        quote = PriceQuote(source="s", symbol="XAUUSD", timestamp=NOW, last=Decimal("3581.20"))
        assert select_price(quote, "mid") == Decimal("3581.20")

    def test_last_field_uses_last(self):
        quote = make_quote(last=Decimal("3590.00"))
        assert select_price(quote, "last") == Decimal("3590.00")

    def test_last_field_falls_back_to_mid(self):
        quote = PriceQuote(
            source="s", symbol="XAUUSD", timestamp=NOW, bid=Decimal("3580"), ask=Decimal("3582")
        )
        assert select_price(quote, "last") == Decimal("3581")


class TestValidateQuote:
    def test_valid_quote(self):
        result = validate(make_quote())
        assert result.valid is True
        assert result.price == Decimal("3581.20")
        assert result.spike_suspected is False

    def test_zero_bid_is_invalid(self):
        assert validate(make_quote(bid=Decimal("0"), ask=Decimal("3581.30"))).valid is False

    def test_negative_ask_is_invalid(self):
        assert validate(make_quote(ask=Decimal("-1"))).valid is False

    def test_inverted_bid_ask_is_invalid(self):
        result = validate(make_quote(bid=Decimal("3582"), ask=Decimal("3581")))
        assert result.valid is False
        assert "inverted" in result.reason

    def test_missing_timestamp_is_invalid(self):
        quote = PriceQuote(source="s", symbol="XAUUSD", timestamp=None, last=Decimal("3581.20"))  # type: ignore[arg-type]
        result = validate(quote)
        assert result.valid is False
        assert "timestamp" in result.reason

    def test_stale_quote_is_invalid(self):
        quote = make_quote(timestamp=NOW - timedelta(seconds=61))
        result = validate(quote)
        assert result.valid is False
        assert result.stale is True
        assert "stale" in result.reason

    def test_quote_at_exact_staleness_boundary_is_valid(self):
        quote = make_quote(timestamp=NOW - timedelta(seconds=60))
        assert validate(quote).valid is True

    def test_price_out_of_range_low_and_high(self):
        low = PriceQuote(source="s", symbol="XAUUSD", timestamp=NOW, last=Decimal("50"))
        high = PriceQuote(source="s", symbol="XAUUSD", timestamp=NOW, last=Decimal("20000"))
        assert validate(low).valid is False
        assert "range" in validate(low).reason
        assert validate(high).valid is False
        assert "range" in validate(high).reason

    def test_non_positive_price_is_invalid(self):
        quote = PriceQuote(source="s", symbol="XAUUSD", timestamp=NOW, last=Decimal("-5"))
        result = validate(quote)
        assert result.valid is False
        assert "positive" in result.reason

    def test_missing_all_prices_is_invalid(self):
        quote = PriceQuote(source="s", symbol="XAUUSD", timestamp=NOW)
        assert validate(quote).valid is False

    def test_last_field_selection(self):
        quote = make_quote(last=Decimal("3590.00"))
        assert validate(quote, price_field="last").price == Decimal("3590.00")
        assert validate(quote, price_field="mid").price == Decimal("3581.20")

    def test_spike_against_reference_is_suspected(self):
        result = validate(make_quote(last=Decimal("4000"), bid=Decimal("3999.9"), ask=Decimal("4000.1")), reference_price=Decimal("3581.20"))
        assert result.valid is False
        assert result.spike_suspected is True

    def test_change_at_threshold_is_not_a_spike(self):
        quote = PriceQuote(source="s", symbol="XAUUSD", timestamp=NOW, last=Decimal("1050"))
        result = validate(quote, reference_price=Decimal("1000"), spike_threshold_pct=Decimal("5"))
        assert result.valid is True
        assert result.spike_suspected is False

    def test_spike_threshold_is_configurable(self):
        quote = PriceQuote(source="s", symbol="XAUUSD", timestamp=NOW, last=Decimal("1060"))
        result = validate(quote, reference_price=Decimal("1000"), spike_threshold_pct=Decimal("10"))
        assert result.spike_suspected is False
