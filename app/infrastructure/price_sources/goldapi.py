"""GoldAPI.io adapter (XAU/USD spot price)."""

from __future__ import annotations

from app.domain.models import PriceQuote
from app.infrastructure.price_sources.base import (
    PriceSource,
    PriceSourceError,
    to_decimal,
    unix_to_datetime,
)

API_URL = "https://www.goldapi.io/api/XAU/USD"


class GoldApiSource(PriceSource):
    name = "goldapi"
    requires_key = True

    def _fetch(self, symbol: str) -> PriceQuote:
        data = self._get(API_URL, headers={"x-access-token": self._api_key})
        if not isinstance(data, dict):
            raise PriceSourceError("goldapi: unexpected response shape")
        if data.get("error"):
            raise PriceSourceError(f"goldapi: {data['error']}")
        if "timestamp" not in data:
            raise PriceSourceError("goldapi: missing timestamp")
        bid = to_decimal(data.get("bid"))
        ask = to_decimal(data.get("ask"))
        last = to_decimal(data.get("price"))
        if last is None and (bid is None or ask is None):
            raise PriceSourceError("goldapi: missing price")
        return PriceQuote.from_values(
            source=self.name,
            symbol=symbol,
            timestamp=unix_to_datetime(data["timestamp"]),
            bid=bid,
            ask=ask,
            last=last,
        )
