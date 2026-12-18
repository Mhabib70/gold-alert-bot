"""Alpha Vantage adapter (CURRENCY_EXCHANGE_RATE, XAU -> USD)."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.domain.models import PriceQuote
from app.infrastructure.price_sources.base import (
    PriceSource,
    PriceSourceError,
    RateLimitError,
    to_decimal,
)

API_URL = "https://www.alphavantage.co/query"


class AlphaVantageSource(PriceSource):
    name = "alphavantage"
    requires_key = True

    def _fetch(self, symbol: str) -> PriceQuote:
        data = self._get(
            API_URL,
            params={
                "function": "CURRENCY_EXCHANGE_RATE",
                "from_currency": "XAU",
                "to_currency": "USD",
                "apikey": self._api_key,
            },
        )
        if not isinstance(data, dict):
            raise PriceSourceError("alphavantage: unexpected response shape")
        if "Note" in data or "Information" in data:
            raise RateLimitError(f"alphavantage: {data.get('Note') or data.get('Information')}")
        if "Error Message" in data:
            raise PriceSourceError(f"alphavantage: {data['Error Message']}")
        payload = data.get("Realtime Currency Exchange Rate")
        if not isinstance(payload, dict):
            raise PriceSourceError("alphavantage: missing exchange rate block")
        rate = to_decimal(payload.get("5. Exchange Rate"))
        if rate is None:
            raise PriceSourceError("alphavantage: missing exchange rate")
        refreshed = str(payload.get("6. Last Refreshed", "")).strip()
        tz_name = str(payload.get("7. Time Zone", "UTC")).strip() or "UTC"
        try:
            naive = datetime.strptime(refreshed, "%Y-%m-%d %H:%M:%S")
            timestamp = naive.replace(tzinfo=ZoneInfo(tz_name)).astimezone(timezone.utc)
        except Exception as exc:  # noqa: BLE001
            raise PriceSourceError("alphavantage: invalid timestamp") from exc
        return PriceQuote.from_values(
            source=self.name, symbol=symbol, timestamp=timestamp, last=rate
        )
