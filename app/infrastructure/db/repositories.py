"""Repository helpers: thin functions over a SQLAlchemy session (no business logic)."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.domain.enums import AlertStatus, OutboxStatus
from app.infrastructure.db.models import (
    Admin,
    Alert,
    ConversationState,
    EventLog,
    OutboxMessage,
    PriceSnapshot,
    Setting,
)

ACTIVE_STATUSES = (AlertStatus.PENDING.value, AlertStatus.PROXIMITY_SENT.value)


# --------------------------------------------------------------------------- events
def record_event(
    session: Session,
    *,
    event_type: str,
    message: str,
    level: str = "INFO",
    actor: str = "system",
    payload: dict | None = None,
    created_at: datetime | None = None,
) -> EventLog:
    """Add an event row to `session` (committed by the caller's transaction)."""
    from app.domain.timeutils import utcnow

    event = EventLog(
        event_type=event_type,
        message=message,
        level=level.upper(),
        actor=str(actor),
        payload_json=json.dumps(payload, ensure_ascii=False, default=str) if payload else None,
        created_at=created_at or utcnow(),
    )
    session.add(event)
    return event


def list_events(session: Session, limit: int = 20) -> list[EventLog]:
    return list(session.scalars(select(EventLog).order_by(EventLog.id.desc()).limit(limit)))


def delete_old_events(session: Session, before: datetime) -> int:
    result = session.execute(delete(EventLog).where(EventLog.created_at < before))
    return int(result.rowcount or 0)


# --------------------------------------------------------------------------- alerts
def get_alert(session: Session, alert_id: int) -> Alert | None:
    return session.get(Alert, alert_id)


def count_active_alerts(session: Session, owner_chat_id: int) -> int:
    stmt = select(func.count(Alert.id)).where(
        Alert.owner_chat_id == owner_chat_id,
        Alert.enabled.is_(True),
        Alert.status.in_(ACTIVE_STATUSES),
    )
    return int(session.scalar(stmt) or 0)


def list_owner_alerts(session: Session, owner_chat_id: int, offset: int, limit: int) -> list[Alert]:
    stmt = (
        select(Alert)
        .where(Alert.owner_chat_id == owner_chat_id)
        .order_by(Alert.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return list(session.scalars(stmt))


def count_owner_alerts(session: Session, owner_chat_id: int) -> int:
    stmt = select(func.count(Alert.id)).where(Alert.owner_chat_id == owner_chat_id)
    return int(session.scalar(stmt) or 0)


def list_all_alerts(
    session: Session, offset: int, limit: int, status: str | None = None
) -> list[Alert]:
    stmt = select(Alert).order_by(Alert.id.desc())
    if status:
        stmt = stmt.where(Alert.status == status)
    return list(session.scalars(stmt.offset(offset).limit(limit)))


def count_all_alerts(session: Session, status: str | None = None) -> int:
    stmt = select(func.count(Alert.id))
    if status:
        stmt = stmt.where(Alert.status == status)
    return int(session.scalar(stmt) or 0)


def list_active_alerts(session: Session) -> list[Alert]:
    stmt = (
        select(Alert)
        .where(Alert.enabled.is_(True), Alert.status.in_(ACTIVE_STATUSES))
        .order_by(Alert.id.asc())
    )
    return list(session.scalars(stmt))


def touch_alert_check(session: Session, alert_id: int, price: Decimal, now: datetime) -> None:
    """Record the latest checked price for an active alert (no version bump)."""
    session.execute(
        update(Alert)
        .where(Alert.id == alert_id, Alert.status.in_(ACTIVE_STATUSES))
        .values(last_price=price, last_checked_at=now)
    )


# --------------------------------------------------------------------------- snapshots
def add_snapshot(
    session: Session,
    *,
    source: str,
    received_at: datetime,
    is_valid: bool,
    reason: str | None = None,
    bid: Decimal | None = None,
    ask: Decimal | None = None,
    mid: Decimal | None = None,
    last: Decimal | None = None,
) -> PriceSnapshot:
    snapshot = PriceSnapshot(
        source=source,
        bid=bid,
        ask=ask,
        mid=mid,
        last=last,
        received_at=received_at,
        is_valid=is_valid,
        reason_if_invalid=reason,
    )
    session.add(snapshot)
    return snapshot


def prune_snapshots(session: Session, keep: int) -> int:
    """Keep only the newest `keep` snapshots."""
    ids = list(
        session.scalars(select(PriceSnapshot.id).order_by(PriceSnapshot.id.desc()).limit(keep))
    )
    if not ids:
        return 0
    result = session.execute(delete(PriceSnapshot).where(PriceSnapshot.id < min(ids)))
    return int(result.rowcount or 0)


def latest_valid_snapshot(session: Session) -> PriceSnapshot | None:
    stmt = (
        select(PriceSnapshot)
        .where(PriceSnapshot.is_valid.is_(True))
        .order_by(PriceSnapshot.id.desc())
        .limit(1)
    )
    return session.scalars(stmt).first()


# --------------------------------------------------------------------------- outbox
def enqueue_outbox(
    session: Session,
    *,
    chat_id: int,
    payload: dict,
    kind: str,
    alert_id: int | None,
    now: datetime,
) -> OutboxMessage:
    message = OutboxMessage(
        chat_id=chat_id,
        payload=json.dumps(payload, ensure_ascii=False),
        kind=kind,
        alert_id=alert_id,
        status=OutboxStatus.QUEUED.value,
        attempts=0,
        next_attempt_at=now,
        created_at=now,
    )
    session.add(message)
    return message


def due_outbox(session: Session, now: datetime, limit: int = 50) -> list[OutboxMessage]:
    stmt = (
        select(OutboxMessage)
        .where(
            OutboxMessage.status == OutboxStatus.QUEUED.value,
            OutboxMessage.next_attempt_at <= now,
        )
        .order_by(OutboxMessage.id.asc())
        .limit(limit)
    )
    return list(session.scalars(stmt))


def get_outbox(session: Session, outbox_id: int) -> OutboxMessage | None:
    return session.get(OutboxMessage, outbox_id)


def claim_outbox(session: Session, outbox_id: int, lease_until: datetime) -> bool:
    """Atomically move one QUEUED row to SENDING (returns False if someone else claimed it)."""
    result = session.execute(
        update(OutboxMessage)
        .where(
            OutboxMessage.id == outbox_id,
            OutboxMessage.status == OutboxStatus.QUEUED.value,
        )
        .values(status=OutboxStatus.SENDING.value, next_attempt_at=lease_until)
    )
    return result.rowcount == 1


def stale_sending_outbox(session: Session, now: datetime) -> list[OutboxMessage]:
    """Rows stuck in SENDING whose lease expired (worker crashed mid-delivery)."""
    stmt = select(OutboxMessage).where(
        OutboxMessage.status == OutboxStatus.SENDING.value,
        OutboxMessage.next_attempt_at <= now,
    )
    return list(session.scalars(stmt))


def requeue_failed_outbox(session: Session, now: datetime) -> int:
    """Reset FAILED rows so they are retried on the next outbox tick."""
    result = session.execute(
        update(OutboxMessage)
        .where(OutboxMessage.status == OutboxStatus.FAILED.value)
        .values(
            status=OutboxStatus.QUEUED.value,
            attempts=0,
            next_attempt_at=now,
            last_error=None,
        )
    )
    return int(result.rowcount or 0)


def count_outbox_by_status(session: Session) -> dict[str, int]:
    rows = session.execute(
        select(OutboxMessage.status, func.count(OutboxMessage.id)).group_by(OutboxMessage.status)
    )
    return {str(status): int(count) for status, count in rows}


# --------------------------------------------------------------------------- settings
def get_setting_row(session: Session, key: str) -> Setting | None:
    return session.get(Setting, key)


def all_settings(session: Session) -> dict[str, str]:
    return {row.key: row.value for row in session.scalars(select(Setting))}


def upsert_setting(session: Session, key: str, value: str, now: datetime) -> None:
    row = session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value, updated_at=now))
    else:
        row.value = value
        row.updated_at = now


# --------------------------------------------------------------------------- admins
def list_db_admins(session: Session) -> list[Admin]:
    return list(session.scalars(select(Admin).order_by(Admin.id.asc())))


def get_db_admin(session: Session, chat_id: int) -> Admin | None:
    return session.scalars(select(Admin).where(Admin.chat_id == chat_id)).first()


def add_db_admin(session: Session, chat_id: int, added_by: int | None, now: datetime) -> Admin:
    admin = Admin(chat_id=chat_id, added_by=added_by, created_at=now)
    session.add(admin)
    return admin


# --------------------------------------------------------------------------- conversations
def get_conversation(session: Session, chat_id: int) -> ConversationState | None:
    return session.get(ConversationState, chat_id)


def save_conversation(
    session: Session, chat_id: int, flow: str, step: str, data: dict, now: datetime
) -> None:
    row = session.get(ConversationState, chat_id)
    encoded = json.dumps(data, ensure_ascii=False)
    if row is None:
        session.add(
            ConversationState(chat_id=chat_id, flow=flow, step=step, data_json=encoded, updated_at=now)
        )
    else:
        row.flow = flow
        row.step = step
        row.data_json = encoded
        row.updated_at = now


def delete_conversation(session: Session, chat_id: int) -> None:
    row = session.get(ConversationState, chat_id)
    if row is not None:
        session.delete(row)


def delete_old_conversations(session: Session, before: datetime) -> int:
    """Drop abandoned wizard states older than `before`."""
    result = session.execute(delete(ConversationState).where(ConversationState.updated_at < before))
    return int(result.rowcount or 0)
