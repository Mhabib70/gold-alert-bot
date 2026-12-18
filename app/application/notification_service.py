"""Transactional outbox: alert messages are enqueued in the same DB transaction that
changes the alert state, then delivered by a separate worker with retries.

This guarantees that a crash between state change and delivery never loses a
message and never produces a duplicate alert for the same state transition.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from app.application.admin_service import AdminService
from app.application.events import EventLogger
from app.application.settings_service import SettingsService
from app.domain.enums import EventType, OutboxKind, OutboxStatus
from app.domain.timeutils import utcnow
from app.infrastructure.bale.client import BaleApiError, BaleClient
from app.infrastructure.db import repositories as repo
from app.infrastructure.db.models import OutboxMessage


class NotificationService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        bale: BaleClient,
        events: EventLogger,
        settings_service: SettingsService,
        admin_service: AdminService,
        *,
        clock=utcnow,
        claim_timeout_sec: int = 120,
    ) -> None:
        self._session_factory = session_factory
        self._bale = bale
        self._events = events
        self._settings = settings_service
        self._admins = admin_service
        self._clock = clock
        self._claim_timeout_sec = max(10, int(claim_timeout_sec))
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ enqueue
    def enqueue(
        self,
        session: Session,
        *,
        chat_id: int,
        payload: dict[str, Any],
        kind: OutboxKind,
        alert_id: int | None = None,
        now: datetime | None = None,
    ) -> OutboxMessage:
        """Add an outbox row inside the caller's transaction (caller commits)."""
        return repo.enqueue_outbox(
            session,
            chat_id=chat_id,
            payload=payload,
            kind=kind.value,
            alert_id=alert_id,
            now=now or self._clock(),
        )

    def enqueue_admin_notice(self, text: str, *, now: datetime | None = None) -> int:
        """Queue a plain-text notice for every admin. Returns the number queued."""
        admin_ids = self._admins.all_admin_ids()
        if not admin_ids:
            return 0
        moment = now or self._clock()
        with self._session_factory() as session:
            for chat_id in admin_ids:
                self.enqueue(
                    session,
                    chat_id=chat_id,
                    payload={"text": text, "parse_mode": "HTML"},
                    kind=OutboxKind.ADMIN_NOTICE,
                    now=moment,
                )
            session.commit()
        return len(admin_ids)

    # ------------------------------------------------------------------ delivery
    def process_outbox(self, *, now: datetime | None = None) -> int:
        """Deliver due outbox rows. Returns the number of rows handled."""
        if not self._lock.acquire(blocking=False):
            return 0
        try:
            moment = now or self._clock()
            self._recover_stale_sending(moment)
            with self._session_factory() as session:
                due_ids = [row.id for row in repo.due_outbox(session, moment)]
            handled = 0
            for outbox_id in due_ids:
                if self._deliver_one(outbox_id, moment):
                    handled += 1
            return handled
        finally:
            self._lock.release()

    def retry_failed(self, *, now: datetime | None = None) -> int:
        """Re-queue every FAILED outbox row (admin action). Returns rows requeued."""
        moment = now or self._clock()
        with self._session_factory() as session:
            count = repo.requeue_failed_outbox(session, moment)
            if count:
                repo.record_event(
                    session,
                    event_type=EventType.OUTBOX_RETRY.value,
                    message=f"{count} پیام ناموفق دوباره در صف ارسال قرار گرفت",
                    level="INFO",
                    actor="admin",
                    created_at=moment,
                )
            session.commit()
        if count:
            self._events.log(
                EventType.OUTBOX_RETRY.value,
                f"{count} failed outbox rows re-queued by admin",
                actor="admin",
            )
        return count

    def _recover_stale_sending(self, moment: datetime) -> None:
        """Re-queue rows whose delivery worker crashed after claiming them."""
        with self._session_factory() as session:
            stale = repo.stale_sending_outbox(session, moment)
            if not stale:
                return
            for row in stale:
                row.attempts += 1
                row.status = OutboxStatus.QUEUED.value
                row.next_attempt_at = moment
                row.last_error = "delivery interrupted; retrying"
                repo.record_event(
                    session,
                    event_type=EventType.OUTBOX_RETRY.value,
                    message=f"پیام {row.kind} در میانهٔ ارسال قطع شد؛ دوباره در صف قرار گرفت",
                    level="WARNING",
                    actor="system",
                    payload={"outbox_id": row.id, "kind": row.kind, "attempts": row.attempts},
                    created_at=moment,
                )
            session.commit()

    def _deliver_one(self, outbox_id: int, moment: datetime) -> bool:
        with self._session_factory() as session:
            row = repo.get_outbox(session, outbox_id)
            if row is None:
                return False
            lease_until = moment + timedelta(seconds=self._claim_timeout_sec)
            claimed = repo.claim_outbox(session, outbox_id, lease_until)
            session.commit()
            if not claimed:
                return False
            chat_id = row.chat_id
            payload = json.loads(row.payload)
            kind = row.kind
            alert_id = row.alert_id
            attempts = row.attempts

        try:
            self._bale.send_message(
                chat_id,
                payload["text"],
                parse_mode=payload.get("parse_mode", "HTML"),
                reply_markup=payload.get("reply_markup"),
            )
        except BaleApiError as exc:
            self._handle_failure(outbox_id, kind, alert_id, attempts, str(exc), moment)
            return True

        with self._session_factory() as session:
            row = repo.get_outbox(session, outbox_id)
            if row is None or row.status != OutboxStatus.SENDING.value:
                return True
            row.status = OutboxStatus.SENT.value
            row.sent_at = moment
            row.attempts = attempts + 1
            row.last_error = None
            repo.record_event(
                session,
                event_type=EventType.OUTBOX_SENT.value,
                message=f"پیام {kind} برای چت {chat_id} ارسال شد",
                actor="system",
                payload={"outbox_id": outbox_id, "kind": kind, "chat_id": chat_id},
                created_at=moment,
            )
            session.commit()
        self._events.log(
            EventType.OUTBOX_SENT.value,
            f"outbox #{outbox_id} ({kind}) delivered to {chat_id}",
            alert_id=alert_id,
            payload={"outbox_id": outbox_id, "kind": kind},
        )
        return True

    def _handle_failure(
        self,
        outbox_id: int,
        kind: str,
        alert_id: int | None,
        attempts: int,
        error: str,
        moment: datetime,
    ) -> None:
        max_attempts = int(self._settings.get("outbox_max_attempts"))
        new_attempts = attempts + 1
        base_backoff = int(self._settings.get("outbox_base_backoff_sec"))
        with self._session_factory() as session:
            row = repo.get_outbox(session, outbox_id)
            if row is None:
                return
            row.attempts = new_attempts
            row.last_error = error[:500]
            if new_attempts >= max_attempts:
                row.status = OutboxStatus.FAILED.value
                event_type = EventType.OUTBOX_FAILED.value
                level = "ERROR"
            else:
                row.status = OutboxStatus.QUEUED.value
                row.next_attempt_at = moment + timedelta(seconds=base_backoff * (2 ** (new_attempts - 1)))
                event_type = EventType.OUTBOX_RETRY.value
                level = "WARNING"
            repo.record_event(
                session,
                event_type=event_type,
                message=f"ارسال پیام {kind} ناموفق بود (تلاش {new_attempts}): {error}",
                level=level,
                actor="system",
                payload={"outbox_id": outbox_id, "kind": kind, "attempts": new_attempts},
                created_at=moment,
            )
            session.commit()
        self._events.log(
            event_type,
            f"outbox #{outbox_id} ({kind}) attempt {new_attempts} failed: {error}",
            level=level,
            alert_id=alert_id,
            payload={"outbox_id": outbox_id, "attempts": new_attempts},
        )
        if new_attempts >= max_attempts:
            self.enqueue_admin_notice(
                f"⚠️ ارسال پیام {kind} برای چت موردنظر پس از {new_attempts} تلاش ناموفق ماند.\nخطا: {error[:200]}",
                now=moment,
            )
