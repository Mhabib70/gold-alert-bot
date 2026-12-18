"""Bybit adapter: keyless, real-time XAUT/USDT spot (gold-backed token, tracks XAU/USD).

Endpoint: ``GET https://api.bybit.com/v5/market/tickers?category=spot&symbol=XAUTUSDT``
Example response::

    {"retCode":0,"retMsg":"OK","time":1797495061571,
     "result":{"category":"spot","list":[{"symbol":"XAUTUSDT",
     "bid1Price":"3657.5","ask1Price":"3657.51","lastPrice":"3657.81", ...}]}}
"""

from __future__ import annotations

from app.domain.models import PriceQuote
from app.infrastructure.price_sources.base import (
    PriceSource,
    PriceSourceError,
    to_decimal,
    unix_to_datetime,
)

API_URL = "https://api.bybit.com/v5/market/tickers"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


class BybitXautSource(PriceSource):
    name = "bybit_xaut"
    requires_key = False

    def _fetch(self, symbol: str) -> PriceQuote:
        data = self._get(
            API_URL,
            params={"category": "spot", "symbol": "XAUTUSDT"},
            headers=HEADERS,
        )
        if not isinstance(data, dict) or int(data.get("retCode", -1)) != 0:
            raise PriceSourceError("bybit_xaut: unexpected response shape")
        result = data.get("result")
        rows = result.get("list") if isinstance(result, dict) else None
        if not isinstance(rows, list) or not rows:
            raise PriceSourceError("bybit_xaut: empty ticker data")
        row = rows[0]
        if not isinstance(row, dict):
            raise PriceSourceError("bybit_xaut: unexpected ticker row")
        last = to_decimal(row.get("lastPrice"))
        bid = to_decimal(row.get("bid1Price"))
        ask = to_decimal(row.get("ask1Price"))
        if last is None or last <= 0:
            raise PriceSourceError("bybit_xaut: missing price")
        ts = data.get("time")
        if ts is None:
            raise PriceSourceError("bybit_xaut: missing timestamp")
        # Bybit returns milliseconds since epoch.
        timestamp = unix_to_datetime(float(ts) / 1000.0)
        return PriceQuote.from_values(
            source=self.name,
            symbol=symbol,
            timestamp=timestamp,
            bid=bid if bid and bid > 0 else None,
            ask=ask if ask and ask > 0 else None,
            last=last,
        )
