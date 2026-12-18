"""Shared building blocks for price source adapters."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Protocol

import httpx

from app.domain.models import PriceQuote


class PriceSourceError(Exception):
    """Base class for all price source failures."""


class RateLimitError(PriceSourceError):
    """The source refused the request because of a rate limit."""


class SourceUnavailableError(PriceSourceError):
    """The source is not configured (for example a missing API key)."""


class HttpStatusError(PriceSourceError):
    def __init__(self, status_code: int, message: str = "") -> None:
        super().__init__(message or f"HTTP {status_code}")
        self.status_code = status_code


class HttpClient(Protocol):
    def get_json(
        self, url: str, *, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None
    ) -> Any: ...


class HttpxJsonClient:
    """Default HTTP client with a hard timeout (<= 5s by default)."""

    def __init__(self, timeout: float = 5.0, client: httpx.Client | None = None) -> None:
        self._timeout = timeout
        self._client = client or httpx.Client()

    def get_json(
        self, url: str, *, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None
    ) -> Any:
        try:
            response = self._client.get(url, params=params, headers=headers, timeout=self._timeout)
        except httpx.HTTPError as exc:
            raise PriceSourceError(f"transport error: {type(exc).__name__}") from exc
        if response.status_code == 429:
            raise RateLimitError("HTTP 429 rate limited")
        if response.status_code >= 400:
            raise HttpStatusError(response.status_code, f"HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise PriceSourceError("invalid JSON response") from exc


class TokenBucket:
    """Simple token bucket rate limiter, one instance per price source."""

    def __init__(
        self,
        capacity: float,
        refill_per_sec: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._capacity = float(capacity)
        self._refill_per_sec = float(refill_per_sec)
        self._clock = clock
        self._tokens = float(capacity)
        self._last = clock()

    def _refill(self) -> None:
        now = self._clock()
        elapsed = max(0.0, now - self._last)
        self._tokens = min(self._capacity, self._tokens + elapsed * self._refill_per_sec)
        self._last = now

    def try_acquire(self, tokens: float = 1.0) -> bool:
        self._refill()
        if self._tokens >= tokens:
            self._tokens -= tokens
            return True
        return False


def unix_to_datetime(value: Any) -> datetime:
    """Convert a unix timestamp (int/float/str) to an aware UTC datetime."""
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise PriceSourceError("invalid timestamp in response") from exc


def to_decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError):
        return None
    return result if result.is_finite() else None


class PriceSource(ABC):
    """Common interface for every price provider: `fetch_quote(symbol) -> PriceQuote`."""

    name: str = "base"
    requires_key: bool = True
    base_currency_symbol = "XAUUSD"

    def __init__(
        self,
        http: HttpClient,
        *,
        api_key: str = "",
        rate_limiter: TokenBucket | None = None,
        timeout: float = 5.0,
    ) -> None:
        self._http = http
        self._api_key = api_key
        self._limiter = rate_limiter
        self._timeout = timeout

    def is_configured(self) -> bool:
        return not self.requires_key or bool(self._api_key)

    def fetch_quote(self, symbol: str = "XAUUSD") -> PriceQuote:
        if not self.is_configured():
            raise SourceUnavailableError(f"{self.name}: API key is not configured")
        if self._limiter is not None and not self._limiter.try_acquire():
            raise RateLimitError(f"{self.name}: local rate limit reached")
        try:
            return self._fetch(symbol)
        except PriceSourceError:
            raise
        except (KeyError, IndexError, TypeError, ValueError, InvalidOperation, ZeroDivisionError) as exc:
            raise PriceSourceError(f"{self.name}: malformed response ({type(exc).__name__})") from exc

    def _get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Perform a JSON GET; transport/HTTP errors surface as PriceSourceError subclasses."""
        try:
            return self._http.get_json(url, params=params, headers=headers)
        except HttpStatusError as exc:
            raise HttpStatusError(exc.status_code, f"{self.name}: {exc}") from exc
        except PriceSourceError as exc:
            raise type(exc)(f"{self.name}: {exc}") from exc

    @abstractmethod
    def _fetch(self, symbol: str) -> PriceQuote:
        """Perform the provider-specific request and parse a PriceQuote."""
