"""Protocols (ports) that decouple application services from concrete interfaces."""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol

from app.domain.models import PriceQuote


class MessageBuilder(Protocol):
    """Builds alert message texts (implemented in `interfaces.bot.templates`)."""

    def proximity(
        self, *, alert: object, price: Decimal, distance_pips: Decimal, disclaimer: str
    ) -> str: ...

    def triggered(self, *, alert: object, disclaimer: str) -> str: ...


class PriceProvider(Protocol):
    """Provides the latest still-valid price for immediate evaluation."""

    def get_valid_price(self, max_age_sec: int | None = None) -> tuple[PriceQuote, Decimal] | None: ...
