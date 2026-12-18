"""gold-api.com adapter: free, keyless, real-time spot XAU/USD.

Endpoint: ``GET https://api.gold-api.com/price/XAU`` (no API key, no signup).
Example response::

    {"currency":"USD","currencySymbol":"$","exchangeRate":1.0,"name":"Gold",
     "price":3682.040039,"symbol":"XAU","updatedAt":"2026-12-17T07:59:07Z",
     "updatedAtReadable":"a few seconds ago"}
"""

from __future__ import annotations

from datetime import datetime, timezone

from app.domain.models import PriceQuote
from app.infrastructure.price_sources.base import (
    PriceSource,
    PriceSourceError,
    to_decimal,
)

API_URL = "https://api.gold-api.com/price/XAU"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


def parse_iso_timestamp(value: object) -> datetime:
    """Parse an ISO-8601 timestamp such as ``2026-12-17T07:59:07Z`` into aware UTC."""
    if not isinstance(value, str) or not value.strip():
        raise PriceSourceError("goldapi_free: missing timestamp")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise PriceSourceError("goldapi_free: invalid timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class GoldApiFreeSource(PriceSource):
    name = "goldapi_free"
    requires_key = False

    def _fetch(self, symbol: str) -> PriceQuote:
        data = self._get(API_URL, headers=HEADERS)
        if not isinstance(data, dict):
            raise PriceSourceError("goldapi_free: unexpected response shape")
        price = to_decimal(data.get("price"))
        if price is None or price <= 0:
            raise PriceSourceError("goldapi_free: missing price")
        timestamp = parse_iso_timestamp(data.get("updatedAt"))
        return PriceQuote.from_values(
            source=self.name,
            symbol=symbol,
            timestamp=timestamp,
            last=price,
        )
