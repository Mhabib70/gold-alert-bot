"""Yahoo Finance adapter (chart API).

Yahoo does not expose a spot ``XAUUSD=X`` chart, so the default symbol is the
COMEX gold futures contract ``GC=F`` (a close, widely used proxy for XAUUSD).
The symbol can be overridden through the ``YAHOO_SYMBOL`` environment variable.

A browser-like ``User-Agent`` is required: without it Yahoo answers HTTP 429.
"""

from __future__ import annotations

import os

from app.domain.models import PriceQuote
from app.infrastructure.price_sources.base import (
    PriceSource,
    PriceSourceError,
    to_decimal,
    unix_to_datetime,
)

SYMBOL = os.getenv("YAHOO_SYMBOL", "GC=F").strip() or "GC=F"
API_URL = f"https://query1.finance.yahoo.com/v8/finance/chart/{SYMBOL}"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


class YahooSource(PriceSource):
    name = "yahoo"
    requires_key = False

    def _fetch(self, symbol: str) -> PriceQuote:
        data = self._get(API_URL, params={"interval": "1m", "range": "1d"}, headers=HEADERS)
        if not isinstance(data, dict):
            raise PriceSourceError("yahoo: unexpected response shape")
        chart = data.get("chart") or {}
        if chart.get("error"):
            raise PriceSourceError(f"yahoo: {chart['error']}")
        results = chart.get("result") or []
        if not results:
            raise PriceSourceError("yahoo: empty result")
        meta = results[0].get("meta") or {}
        last = to_decimal(meta.get("regularMarketPrice"))
        bid = to_decimal(meta.get("bid"))
        ask = to_decimal(meta.get("ask"))
        if last is None and (bid is None or ask is None):
            raise PriceSourceError("yahoo: missing price")
        if "regularMarketTime" not in meta:
            raise PriceSourceError("yahoo: missing timestamp")
        return PriceQuote.from_values(
            source=self.name,
            symbol=symbol,
            timestamp=unix_to_datetime(meta["regularMarketTime"]),
            bid=bid,
            ask=ask,
            last=last,
        )
