"""MetalpriceAPI adapter (latest XAU rate, USD base)."""

from __future__ import annotations

from decimal import Decimal

from app.domain.models import PriceQuote
from app.infrastructure.price_sources.base import (
    PriceSource,
    PriceSourceError,
    RateLimitError,
    to_decimal,
    unix_to_datetime,
)

API_URL = "https://api.metalpriceapi.com/v1/latest"


class MetalpriceApiSource(PriceSource):
    name = "metalpriceapi"
    requires_key = True

    def _fetch(self, symbol: str) -> PriceQuote:
        data = self._get(
            API_URL,
            params={"api_key": self._api_key, "base": "USD", "currencies": "XAU"},
        )
        if not isinstance(data, dict):
            raise PriceSourceError("metalpriceapi: unexpected response shape")
        if not data.get("success", False):
            error = data.get("error") or {}
            message = str(error.get("info") or error.get("message") or "provider error")
            if str(error.get("code")) == "429" or "rate" in message.lower() or "limit" in message.lower():
                raise RateLimitError(f"metalpriceapi: {message}")
            raise PriceSourceError(f"metalpriceapi: {message}")
        rates = data.get("rates") or {}
        price: Decimal | None = None
        if "XAUUSD" in rates:
            price = to_decimal(rates["XAUUSD"])
        elif "XAU" in rates:
            per_usd = to_decimal(rates["XAU"])
            if per_usd is not None and per_usd > 0:
                price = Decimal("1") / per_usd
        if price is None:
            raise PriceSourceError("metalpriceapi: missing XAU rate")
        if "timestamp" not in data:
            raise PriceSourceError("metalpriceapi: missing timestamp")
        return PriceQuote.from_values(
            source=self.name,
            symbol=symbol,
            timestamp=unix_to_datetime(data["timestamp"]),
            last=price,
        )
