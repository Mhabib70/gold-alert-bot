"""Adapter tests using recorded fixtures only (no network access)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.domain.pricing import format_price, select_price
from app.infrastructure.price_sources.alphavantage import AlphaVantageSource
from app.infrastructure.price_sources.bybit import BybitXautSource
from app.infrastructure.price_sources.base import (
    PriceSourceError,
    RateLimitError,
    SourceUnavailableError,
    TokenBucket,
)
from app.infrastructure.price_sources.goldapi import GoldApiSource
from app.infrastructure.price_sources.goldapi_free import GoldApiFreeSource
from app.infrastructure.price_sources.metalpriceapi import MetalpriceApiSource
from app.infrastructure.price_sources.okx import OkxXautSource
from app.infrastructure.price_sources.twelvedata import TwelveDataSource
from app.infrastructure.price_sources.yahoo import YahooSource

EXPECTED_TS = datetime(2025, 12, 17, 10, 0, 0, tzinfo=timezone.utc)


def load(name: str):
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "fixtures" / name
    return json.loads(path.read_text(encoding="utf-8"))


class FakeHttp:
    def __init__(self, routes: dict) -> None:
        self.routes = routes
        self.calls: list[dict] = []

    def get_json(self, url, *, params=None, headers=None):
        self.calls.append({"url": url, "params": params or {}, "headers": headers or {}})
        for key, value in self.routes.items():
            if key in url:
                if isinstance(value, Exception):
                    raise value
                return value
        raise AssertionError(f"unexpected URL in test: {url}")


class TestTwelveData:
    def test_parses_quote_fixture(self):
        http = FakeHttp({"api.twelvedata.com": load("twelvedata_quote.json")})
        source = TwelveDataSource(http, api_key="k")
        quote = source.fetch_quote("XAUUSD")
        assert quote.source == "twelvedata"
        assert quote.timestamp == EXPECTED_TS
        assert quote.last == Decimal("3581.20")
        assert select_price(quote, "mid") == Decimal("3581.20")
        assert http.calls[0]["params"]["apikey"] == "k"
        assert http.calls[0]["params"]["symbol"] == "XAU/USD"

    def test_prefers_last_quote_at_over_day_timestamp(self):
        payload = {
            "symbol": "XAU/USD",
            "timestamp": 1765929600,
            "last_quote_at": 1765965600,
            "close": "3581.20",
            "is_market_open": True,
        }
        http = FakeHttp({"api.twelvedata.com": payload})
        quote = TwelveDataSource(http, api_key="k").fetch_quote("XAUUSD")
        assert quote.timestamp == EXPECTED_TS
        assert quote.last == Decimal("3581.20")

    def test_error_payload_raises(self):
        http = FakeHttp({"api.twelvedata.com": load("twelvedata_error.json")})
        with pytest.raises(RateLimitError):
            TwelveDataSource(http, api_key="k").fetch_quote()

    def test_missing_key_raises_without_http_call(self):
        http = FakeHttp({})
        with pytest.raises(SourceUnavailableError):
            TwelveDataSource(http, api_key="").fetch_quote()
        assert http.calls == []


class TestAlphaVantage:
    def test_parses_quote_fixture(self):
        http = FakeHttp({"alphavantage.co": load("alphavantage_rate.json")})
        quote = AlphaVantageSource(http, api_key="k").fetch_quote()
        assert quote.last == Decimal("3581.20000000")
        assert format_price(quote.last) == "3581.20"
        assert quote.timestamp == EXPECTED_TS

    def test_rate_limit_note_raises(self):
        http = FakeHttp({"alphavantage.co": load("alphavantage_limit.json")})
        with pytest.raises(RateLimitError):
            AlphaVantageSource(http, api_key="k").fetch_quote()

    def test_malformed_payload_raises(self):
        http = FakeHttp({"alphavantage.co": {"unexpected": True}})
        with pytest.raises(PriceSourceError):
            AlphaVantageSource(http, api_key="k").fetch_quote()


class TestMetalpriceApi:
    def test_inverts_xau_rate(self):
        http = FakeHttp({"metalpriceapi.com": load("metalpriceapi_latest.json")})
        quote = MetalpriceApiSource(http, api_key="k").fetch_quote()
        assert format_price(quote.last) == "3581.20"
        assert quote.timestamp == EXPECTED_TS

    def test_uses_direct_xauusd_rate_when_present(self):
        data = load("metalpriceapi_latest.json")
        data["rates"] = {"XAUUSD": 3590.5}
        http = FakeHttp({"metalpriceapi.com": data})
        quote = MetalpriceApiSource(http, api_key="k").fetch_quote()
        assert quote.last == Decimal("3590.5")

    def test_unsuccessful_response_raises(self):
        http = FakeHttp({"metalpriceapi.com": {"success": False, "error": {"code": 429, "info": "Rate limit exceeded"}}})
        with pytest.raises(RateLimitError):
            MetalpriceApiSource(http, api_key="k").fetch_quote()


class TestGoldApi:
    def test_parses_bid_ask_and_price(self):
        http = FakeHttp({"goldapi.io": load("goldapi_price.json")})
        quote = GoldApiSource(http, api_key="k").fetch_quote()
        assert quote.bid == Decimal("3580.9")
        assert quote.ask == Decimal("3581.5")
        assert quote.mid == Decimal("3581.2")
        assert quote.last == Decimal("3581.2")
        assert quote.timestamp == EXPECTED_TS
        assert http.calls[0]["headers"]["x-access-token"] == "k"

    def test_error_field_raises(self):
        http = FakeHttp({"goldapi.io": {"error": "Invalid API key"}})
        with pytest.raises(PriceSourceError):
            GoldApiSource(http, api_key="k").fetch_quote()


class TestGoldApiFree:
    def test_parses_spot_price_fixture(self):
        http = FakeHttp({"api.gold-api.com": load("goldapi_free_price.json")})
        quote = GoldApiFreeSource(http).fetch_quote()
        assert quote.source == "goldapi_free"
        assert quote.last == Decimal("3682.040039")
        assert quote.mid is None
        assert quote.timestamp == EXPECTED_TS

    def test_missing_price_raises(self):
        http = FakeHttp({"api.gold-api.com": {"symbol": "XAU", "updatedAt": "2025-12-17T10:00:00Z"}})
        with pytest.raises(PriceSourceError):
            GoldApiFreeSource(http).fetch_quote()

    def test_invalid_timestamp_raises(self):
        http = FakeHttp({"api.gold-api.com": {"price": 3682.0, "updatedAt": "not-a-date"}})
        with pytest.raises(PriceSourceError):
            GoldApiFreeSource(http).fetch_quote()

    def test_does_not_require_api_key(self):
        assert GoldApiFreeSource(FakeHttp({})).is_configured() is True


class TestOkxXaut:
    def test_parses_ticker_fixture(self):
        http = FakeHttp({"www.okx.com": load("okx_xaut.json")})
        quote = OkxXautSource(http).fetch_quote()
        assert quote.source == "okx_xaut"
        assert quote.last == Decimal("3657.6")
        assert quote.bid == Decimal("3657.9")
        assert quote.ask == Decimal("3658")
        assert quote.mid == Decimal("3657.95")
        assert quote.timestamp == EXPECTED_TS

    def test_error_code_raises(self):
        http = FakeHttp({"www.okx.com": {"code": "51000", "msg": "bad request", "data": []}})
        with pytest.raises(PriceSourceError):
            OkxXautSource(http).fetch_quote()

    def test_does_not_require_api_key(self):
        assert OkxXautSource(FakeHttp({})).is_configured() is True


class TestBybitXaut:
    def test_parses_ticker_fixture(self):
        http = FakeHttp({"api.bybit.com": load("bybit_xaut.json")})
        quote = BybitXautSource(http).fetch_quote()
        assert quote.source == "bybit_xaut"
        assert quote.last == Decimal("3657.81")
        assert quote.bid == Decimal("3657.5")
        assert quote.ask == Decimal("3657.51")
        assert quote.timestamp == EXPECTED_TS

    def test_nonzero_retcode_raises(self):
        http = FakeHttp({"api.bybit.com": {"retCode": 10001, "retMsg": "bad", "result": {}}})
        with pytest.raises(PriceSourceError):
            BybitXautSource(http).fetch_quote()

    def test_does_not_require_api_key(self):
        assert BybitXautSource(FakeHttp({})).is_configured() is True


class TestYahoo:
    def test_parses_chart_meta(self):
        http = FakeHttp({"query1.finance.yahoo.com": load("yahoo_chart.json")})
        quote = YahooSource(http).fetch_quote()
        assert quote.last == Decimal("3581.2")
        assert quote.mid == Decimal("3581.2")
        assert quote.timestamp == EXPECTED_TS

    def test_empty_result_raises(self):
        http = FakeHttp({"query1.finance.yahoo.com": {"chart": {"result": [], "error": None}}})
        with pytest.raises(PriceSourceError):
            YahooSource(http).fetch_quote()

    def test_does_not_require_api_key(self):
        assert YahooSource(FakeHttp({})).is_configured() is True


class TestTokenBucket:
    def test_burst_then_refill(self):
        now = [100.0]
        bucket = TokenBucket(capacity=2, refill_per_sec=0.5, clock=lambda: now[0])
        assert bucket.try_acquire() is True
        assert bucket.try_acquire() is True
        assert bucket.try_acquire() is False
        now[0] += 2.0
        assert bucket.try_acquire() is True
        assert bucket.try_acquire() is False

    def test_source_is_rate_limited_locally(self):
        now = [0.0]
        limiter = TokenBucket(capacity=1, refill_per_sec=0.01, clock=lambda: now[0])
        http = FakeHttp({"api.twelvedata.com": load("twelvedata_quote.json")})
        source = TwelveDataSource(http, api_key="k", rate_limiter=limiter)
        source.fetch_quote()
        with pytest.raises(RateLimitError):
            source.fetch_quote()
        assert len(http.calls) == 1
