"""OKX adapter: keyless, real-time XAUT/USDT spot (gold-backed token, tracks XAU/USD).

Endpoint: ``GET https://www.okx.com/api/v5/market/ticker?instId=XAUT-USDT``
Example response::

    {"code":"0","msg":"","data":[{"instType":"SPOT","instId":"XAUT-USDT",
     "last":"3657.6","askPx":"3658","bidPx":"3657.9","ts":"1797495059477", ...}]}
"""

from __future__ import annotations

from app.domain.models import PriceQuote
from app.infrastructure.price_sources.base import (
    PriceSource,
    PriceSourceError,
    to_decimal,
    unix_to_datetime,
)

API_URL = "https://www.okx.com/api/v5/market/ticker"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


class OkxXautSource(PriceSource):
    name = "okx_xaut"
    requires_key = False

    def _fetch(self, symbol: str) -> PriceQuote:
        data = self._get(API_URL, params={"instId": "XAUT-USDT"}, headers=HEADERS)
        if not isinstance(data, dict) or str(data.get("code")) != "0":
            raise PriceSourceError("okx_xaut: unexpected response shape")
        rows = data.get("data")
        if not isinstance(rows, list) or not rows:
            raise PriceSourceError("okx_xaut: empty ticker data")
        row = rows[0]
        if not isinstance(row, dict):
            raise PriceSourceError("okx_xaut: unexpected ticker row")
        last = to_decimal(row.get("last"))
        bid = to_decimal(row.get("bidPx"))
        ask = to_decimal(row.get("askPx"))
        if last is None or last <= 0:
            raise PriceSourceError("okx_xaut: missing price")
        ts = row.get("ts")
        if ts is None:
            raise PriceSourceError("okx_xaut: missing timestamp")
        # OKX returns milliseconds since epoch.
        timestamp = unix_to_datetime(float(ts) / 1000.0)
        return PriceQuote.from_values(
            source=self.name,
            symbol=symbol,
            timestamp=timestamp,
            bid=bid if bid and bid > 0 else None,
            ask=ask if ask and ask > 0 else None,
            last=last,
        )
