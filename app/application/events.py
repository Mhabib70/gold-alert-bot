"""Event logging: writes to the `event_logs` table and to the Python logger."""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.infrastructure.db import repositories as repo
from app.infrastructure.db.models import EventLog

logger = logging.getLogger("gold_alert_bot.events")


class EventLogger:
    """Persists structured events; never raises to callers."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def log(
        self,
        event_type: str,
        message: str,
        *,
        level: str = "INFO",
        actor: str | int = "system",
        alert_id: int | None = None,
        payload: dict[str, Any] | None = None,
        persist: bool = True,
    ) -> None:
        data: dict[str, Any] = dict(payload or {})
        if alert_id is not None:
            data["alert_id"] = alert_id
        python_level = getattr(logging, level.upper(), logging.INFO)
        logger.log(
            python_level,
            "%s | actor=%s | %s",
            event_type,
            actor,
            message,
            extra={
                "event_type": event_type,
                "actor": str(actor),
                "alert_id": alert_id,
                "payload": data or None,
            },
        )
        if not persist:
            return
        try:
            with self._session_factory() as session:
                event = EventLog(
                    level=level.upper(),
                    event_type=event_type,
                    actor=str(actor),
                    message=message,
                    payload_json=json.dumps(data, ensure_ascii=False, default=str) if data else None,
                )
                session.add(event)
                session.commit()
        except Exception as exc:  # noqa: BLE001 - logging must never crash the caller
            logger.warning("Failed to persist event %s: %s", event_type, exc)

    def recent(self, limit: int = 20) -> list[EventLog]:
        with self._session_factory() as session:
            return repo.list_events(session, limit=limit)
