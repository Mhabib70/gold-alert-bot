"""TwelveData adapter (quote endpoint, XAU/USD)."""

from __future__ import annotations

from app.domain.models import PriceQuote
from app.infrastructure.price_sources.base import (
    PriceSource,
    PriceSourceError,
    to_decimal,
    unix_to_datetime,
)

API_URL = "https://api.twelvedata.com/quote"


class TwelveDataSource(PriceSource):
    name = "twelvedata"
    requires_key = True

    def _fetch(self, symbol: str) -> PriceQuote:
        data = self._get(API_URL, params={"symbol": "XAU/USD", "apikey": self._api_key})
        if not isinstance(data, dict):
            raise PriceSourceError("twelvedata: unexpected response shape")
        if data.get("status") == "error" or ("code" in data and "price" not in data and "close" not in data):
            message = str(data.get("message", "provider error"))
            if data.get("code") == 429:
                from app.infrastructure.price_sources.base import RateLimitError

                raise RateLimitError(f"twelvedata: {message}")
            raise PriceSourceError(f"twelvedata: {message}")
        if "timestamp" not in data and "last_quote_at" not in data:
            raise PriceSourceError("twelvedata: missing timestamp")
        # For forex/spot symbols the top-level `timestamp` is only the start of
        # the quote day; `last_quote_at` is the actual time of the latest tick.
        raw_ts = data.get("last_quote_at")
        if raw_ts in (None, "", 0, "0"):
            raw_ts = data["timestamp"]
        timestamp = unix_to_datetime(raw_ts)
        last = to_decimal(data.get("close") or data.get("price"))
        bid = to_decimal(data.get("bid"))
        ask = to_decimal(data.get("ask"))
        if last is None and (bid is None or ask is None):
            raise PriceSourceError("twelvedata: no price fields")
        return PriceQuote.from_values(
            source=self.name,
            symbol=symbol,
            timestamp=timestamp,
            bid=bid,
            ask=ask,
            last=last,
        )
