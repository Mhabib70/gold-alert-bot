"""Registry that builds all configured price source adapters from settings."""

from __future__ import annotations

from app.config import Settings
from app.infrastructure.price_sources.alphavantage import AlphaVantageSource
from app.infrastructure.price_sources.bybit import BybitXautSource
from app.infrastructure.price_sources.base import (
    HttpClient,
    HttpxJsonClient,
    PriceSource,
    TokenBucket,
)
from app.infrastructure.price_sources.goldapi import GoldApiSource
from app.infrastructure.price_sources.goldapi_free import GoldApiFreeSource
from app.infrastructure.price_sources.metalpriceapi import MetalpriceApiSource
from app.infrastructure.price_sources.okx import OkxXautSource
from app.infrastructure.price_sources.twelvedata import TwelveDataSource
from app.infrastructure.price_sources.yahoo import YahooSource

ADAPTERS: dict[str, type[PriceSource]] = {
    "goldapi_free": GoldApiFreeSource,
    "twelvedata": TwelveDataSource,
    "okx_xaut": OkxXautSource,
    "bybit_xaut": BybitXautSource,
    "alphavantage": AlphaVantageSource,
    "metalpriceapi": MetalpriceApiSource,
    "goldapi": GoldApiSource,
    "yahoo": YahooSource,
}

KEY_SETTINGS: dict[str, str] = {
    "goldapi_free": "",
    "twelvedata": "twelvedata_api_key",
    "okx_xaut": "",
    "bybit_xaut": "",
    "alphavantage": "alphavantage_api_key",
    "metalpriceapi": "metalpriceapi_key",
    "goldapi": "goldapi_key",
    "yahoo": "",
}


def build_sources(settings: Settings, http: HttpClient | None = None) -> dict[str, PriceSource]:
    """Instantiate one adapter per known source, each with its own rate limiter."""
    client = http or HttpxJsonClient(timeout=settings.price_request_timeout_sec)
    refill_per_sec = settings.source_rate_limit_per_min / 60.0
    sources: dict[str, PriceSource] = {}
    for name, adapter_cls in ADAPTERS.items():
        key_attr = KEY_SETTINGS.get(name, "")
        api_key = getattr(settings, key_attr, "") if key_attr else ""
        limiter = TokenBucket(capacity=settings.source_rate_burst, refill_per_sec=refill_per_sec)
        sources[name] = adapter_cls(
            client,
            api_key=api_key,
            rate_limiter=limiter,
            timeout=settings.price_request_timeout_sec,
        )
    return sources
