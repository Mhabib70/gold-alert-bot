"""UTC storage / local display helpers (all DB timestamps are stored in UTC)."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def utcnow() -> datetime:
    """Current time as an aware UTC datetime."""
    return datetime.now(timezone.utc)


def ensure_utc(value: datetime) -> datetime:
    """Treat naive datetimes as UTC and convert aware ones to UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def to_local(value: datetime | None, tz_name: str, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """Format a stored UTC datetime in the configured display timezone."""
    if value is None:
        return "-"
    return ensure_utc(value).astimezone(ZoneInfo(tz_name)).strftime(fmt)
