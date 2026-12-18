"""Structured logging helpers and secret masking."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

_SECRET_KEYS = ("token", "api_key", "apikey", "secret", "password")


def mask_secret(value: str | None) -> str:
    """Return a masked representation of a secret (never the full value)."""
    if not value:
        return "<empty>"
    if len(value) <= 4:
        return "****"
    return "****" + value[-4:]


class JsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in ("event_type", "actor", "alert_id", "payload"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(level: str = "INFO", json_logs: bool = False) -> None:
    """Configure the root logger once."""
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler()
    if json_logs:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
        )
    root.addHandler(handler)
    # httpx logs full request URLs at INFO which may contain API keys -> silence it.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)


def redact_mapping(data: dict[str, object]) -> dict[str, object]:
    """Mask values whose key looks like a secret before logging payloads."""
    clean: dict[str, object] = {}
    for key, value in data.items():
        lowered = key.lower()
        if any(secret in lowered for secret in _SECRET_KEYS):
            clean[key] = mask_secret(str(value))
        else:
            clean[key] = value
    return clean
