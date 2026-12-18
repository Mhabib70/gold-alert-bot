"""Alert use cases: create / update / delete / toggle / list and price evaluation.

Concurrency model
-----------------
* Every alert state transition is an optimistic UPDATE guarded by
  ``WHERE id = :id AND status = :old_status AND version = :old_version``.
* The state change and the outbox row are written in the *same* transaction,
  so a crash can never deliver an alert twice or lose one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

from app.application.errors import LimitExceededError, NotFoundError, ValidationError
from app.application.events import EventLogger
from app.application.ports import MessageBuilder, PriceProvider
from app.application.settings_service import SettingsService
from app.application.validation import (
    MAX_PROXIMITY_PIPS,
    PIPS_QUANT,
    parse_direction,
    parse_price,
    parse_proximity_pips,
    validate_title,
)
from app.config import Settings
from app.domain.enums import (
    AlertAction,
    AlertStatus,
    Direction,
    EventType,
    OutboxKind,
)
from app.domain.evaluator import evaluate_alert
from app.domain.models import AlertDecision, AlertSnapshot
from app.domain.pricing import compute_distance_pips, to_decimal
from app.domain.timeutils import utcnow
from app.infrastructure.db import repositories as repo
from app.infrastructure.db.models import Alert

ACTIVE_STATUSES = (AlertStatus.PENDING.value, AlertStatus.PROXIMITY_SENT.value)
DEFAULT_PAGE_SIZE = 5
EDITABLE_FIELDS = ("target_price", "direction", "main_title", "sub_title", "proximity_pips")


@dataclass(frozen=True)
class AlertPage:
    items: list[Alert]
    page: int
    pages: int
    total: int

    @property
    def has_prev(self) -> bool:
        return self.page > 0

    @property
    def has_next(self) -> bool:
        return self.page + 1 < self.pages


class AlertService:
    def __init__(
        self,
        session_factory: sessionmaker[Session],
        env: Settings,
        settings_service: SettingsService,
        events: EventLogger,
        price_provider: PriceProvider,
        notifier,  # NotificationService (duck-typed)
        message_builder: MessageBuilder,
        *,
        clock=utcnow,
    ) -> None:
        self._session_factory = session_factory
        self._env = env
        self._settings = settings_service
        self._events = events
        self._prices = price_provider
        self._notifier = notifier
        self._messages = message_builder
        self._clock = clock

    # ------------------------------------------------------------------ queries
    def get_alert(self, alert_id: int) -> Alert | None:
        with self._session_factory() as session:
            return repo.get_alert(session, alert_id)

    def get_alert_for(self, alert_id: int, actor_chat_id: int, *, is_admin: bool = False) -> Alert:
        with self._session_factory() as session:
            alert = repo.get_alert(session, alert_id)
            if alert is None or (alert.owner_chat_id != actor_chat_id and not is_admin):
                raise NotFoundError("هشدار مورد نظر پیدا نشد.")
            return alert

    def list_alerts(self, owner_chat_id: int, page: int = 0, page_size: int = DEFAULT_PAGE_SIZE) -> AlertPage:
        with self._session_factory() as session:
            total = repo.count_owner_alerts(session, owner_chat_id)
            pages = max(1, (total + page_size - 1) // page_size)
            page = min(max(page, 0), pages - 1)
            items = repo.list_owner_alerts(session, owner_chat_id, page * page_size, page_size)
        return AlertPage(items=items, page=page, pages=pages, total=total)

    def list_all_alerts(
        self, page: int = 0, *, status: str | None = None, page_size: int = DEFAULT_PAGE_SIZE
    ) -> AlertPage:
        with self._session_factory() as session:
            total = repo.count_all_alerts(session, status)
            pages = max(1, (total + page_size - 1) // page_size)
            page = min(max(page, 0), pages - 1)
            items = repo.list_all_alerts(session, page * page_size, page_size, status)
        return AlertPage(items=items, page=page, pages=pages, total=total)

    def count_active_alerts(self, owner_chat_id: int) -> int:
        with self._session_factory() as session:
            return repo.count_active_alerts(session, owner_chat_id)

    # ------------------------------------------------------------------ validation
    def _validate_fields(self, changes: dict) -> dict:
        cleaned: dict = {}
        if "target_price" in changes and changes["target_price"] is not None:
            cleaned["target_price"] = parse_price(
                changes["target_price"], min_price=self._env.price_min, max_price=self._env.price_max
            )
        if "direction" in changes and changes["direction"] is not None:
            cleaned["direction"] = parse_direction(changes["direction"]).value
        if "main_title" in changes:
            cleaned["main_title"] = validate_title(changes["main_title"], field_label="عنوان اصلی")
        if "sub_title" in changes:
            cleaned["sub_title"] = validate_title(changes["sub_title"], field_label="عنوان فرعی")
        if "proximity_pips" in changes and changes["proximity_pips"] is not None:
            cleaned["proximity_pips"] = parse_proximity_pips(
                changes["proximity_pips"], max_pips=MAX_PROXIMITY_PIPS
            )
        return cleaned

    # ------------------------------------------------------------------ commands
    def create_alert(
        self,
        *,
        owner_chat_id: int,
        owner_user_id: int | None = None,
        target_price: object,
        direction: object,
        main_title: str = "",
        sub_title: str = "",
        proximity_pips: object | None = None,
        enabled: bool = True,
    ) -> Alert:
        fields = self._validate_fields(
            {
                "target_price": target_price,
                "direction": direction,
                "main_title": main_title,
                "sub_title": sub_title,
                "proximity_pips": proximity_pips
                if proximity_pips is not None
                else self._settings.get("default_proximity_pips"),
            }
        )
        now = self._clock()
        max_alerts = int(self._settings.get("max_alerts_per_user"))
        with self._session_factory() as session:
            if enabled and repo.count_active_alerts(session, owner_chat_id) >= max_alerts:
                raise LimitExceededError(
                    f"حداکثر تعداد هشدار فعال ({max_alerts}) تکمیل شده است. ابتدا یک هشدار را غیرفعال یا حذف کنید."
                )
            alert = Alert(
                owner_chat_id=owner_chat_id,
                owner_user_id=owner_user_id,
                symbol="XAUUSD",
                target_price=fields["target_price"],
                direction=fields["direction"],
                main_title=fields.get("main_title", ""),
                sub_title=fields.get("sub_title", ""),
                proximity_pips=fields["proximity_pips"],
                enabled=bool(enabled),
                status=AlertStatus.PENDING.value if enabled else AlertStatus.DISABLED.value,
                created_at=now,
                updated_at=now,
                version=0,
            )
            session.add(alert)
            session.flush()
            alert_id = alert.id
            repo.record_event(
                session,
                event_type=EventType.ALERT_CREATED.value,
                message=f"هشدار #{alert_id} ثبت شد",
                actor=owner_chat_id,
                payload={
                    "alert_id": alert_id,
                    "target_price": str(fields["target_price"]),
                    "direction": fields["direction"],
                    "proximity_pips": str(fields["proximity_pips"]),
                    "enabled": bool(enabled),
                },
                created_at=now,
            )
            session.commit()
        self._events.log(
            EventType.ALERT_CREATED.value,
            f"alert #{alert_id} created ({fields['direction']} @ {fields['target_price']})",
            actor=owner_chat_id,
            alert_id=alert_id,
            persist=False,
        )
        if enabled:
            self._evaluate_now(alert_id, now)
        return self.get_alert(alert_id)  # type: ignore[return-value]

    def toggle_alert(
        self, alert_id: int, *, actor_chat_id: int, enabled: bool, is_admin: bool = False
    ) -> Alert:
        now = self._clock()
        with self._session_factory() as session:
            alert = self._owned(session, alert_id, actor_chat_id, is_admin)
            values: dict = {"version": alert.version + 1, "updated_at": now}
            if enabled:
                values.update(
                    enabled=True,
                    status=AlertStatus.PENDING.value,
                    proximity_sent_at=None,
                    triggered_at=None,
                )
                event_type = EventType.ALERT_ENABLED.value
                message = f"هشدار #{alert_id} فعال شد"
            else:
                values.update(enabled=False, status=AlertStatus.DISABLED.value)
                event_type = EventType.ALERT_DISABLED.value
                message = f"هشدار #{alert_id} غیرفعال شد"
            result = session.execute(
                update(Alert)
                .where(Alert.id == alert_id, Alert.version == alert.version)
                .values(**values)
            )
            if result.rowcount != 1:
                session.rollback()
                raise ValidationError("این هشدار هم‌زمان تغییر کرد؛ لطفاً دوباره تلاش کنید.")
            repo.record_event(
                session,
                event_type=event_type,
                message=message,
                actor=actor_chat_id,
                payload={"alert_id": alert_id, "enabled": enabled},
                created_at=now,
            )
            session.commit()
        self._events.log(event_type, message, actor=actor_chat_id, alert_id=alert_id, persist=False)
        if enabled:
            self._evaluate_now(alert_id, now)
        return self.get_alert(alert_id)  # type: ignore[return-value]

    def update_alert(
        self,
        alert_id: int,
        *,
        actor_chat_id: int,
        is_admin: bool = False,
        **changes,
    ) -> Alert:
        unknown = set(changes) - set(EDITABLE_FIELDS)
        if unknown:
            raise ValidationError("فیلد قابل ویرایش نیست.")
        cleaned = self._validate_fields(changes)
        if not cleaned:
            raise ValidationError("مقدار جدیدی برای ویرایش مشخص نشده است.")
        now = self._clock()
        evaluate_after = False
        with self._session_factory() as session:
            alert = self._owned(session, alert_id, actor_chat_id, is_admin)
            values: dict = {**cleaned, "version": alert.version + 1, "updated_at": now}
            was_triggered = alert.status == AlertStatus.TRIGGERED.value
            if not was_triggered and alert.enabled:
                values.update(
                    status=AlertStatus.PENDING.value,
                    proximity_sent_at=None,
                    triggered_at=None,
                )
                evaluate_after = True
            result = session.execute(
                update(Alert)
                .where(Alert.id == alert_id, Alert.version == alert.version)
                .values(**values)
            )
            if result.rowcount != 1:
                session.rollback()
                raise ValidationError("این هشدار هم‌زمان تغییر کرد؛ لطفاً دوباره تلاش کنید.")
            repo.record_event(
                session,
                event_type=EventType.ALERT_UPDATED.value,
                message=f"هشدار #{alert_id} ویرایش شد",
                actor=actor_chat_id,
                payload={"alert_id": alert_id, "changed": {k: str(v) for k, v in cleaned.items()}},
                created_at=now,
            )
            session.commit()
        self._events.log(
            EventType.ALERT_UPDATED.value,
            f"alert #{alert_id} updated: {', '.join(cleaned)}",
            actor=actor_chat_id,
            alert_id=alert_id,
            persist=False,
        )
        if evaluate_after:
            self._evaluate_now(alert_id, now)
        return self.get_alert(alert_id)  # type: ignore[return-value]

    def delete_alert(self, alert_id: int, *, actor_chat_id: int, is_admin: bool = False) -> None:
        now = self._clock()
        with self._session_factory() as session:
            alert = self._owned(session, alert_id, actor_chat_id, is_admin)
            session.delete(alert)
            repo.record_event(
                session,
                event_type=EventType.ALERT_DELETED.value,
                message=f"هشدار #{alert_id} حذف شد",
                actor=actor_chat_id,
                payload={"alert_id": alert_id},
                created_at=now,
            )
            session.commit()
        self._events.log(
            EventType.ALERT_DELETED.value,
            f"alert #{alert_id} deleted",
            actor=actor_chat_id,
            alert_id=alert_id,
            persist=False,
        )

    # ------------------------------------------------------------------ evaluation
    def evaluate_all(self, price: Decimal, now: datetime | None = None) -> int:
        """Evaluate every active alert against one price; returns emitted alert count."""
        moment = now or self._clock()
        with self._session_factory() as session:
            ids = [alert.id for alert in repo.list_active_alerts(session)]
        emitted = 0
        for alert_id in ids:
            decision = self._apply_decision(alert_id, price, moment)
            if decision is not None and not decision.is_noop:
                emitted += 1
        return emitted

    def _evaluate_now(self, alert_id: int, now: datetime | None = None) -> AlertDecision | None:
        moment = now or self._clock()
        stale_after = int(self._settings.get("price_stale_after_sec"))
        info = self._prices.get_valid_price(stale_after)
        if info is None:
            return None
        _quote, price = info
        return self._apply_decision(alert_id, price, moment)

    def _apply_decision(self, alert_id: int, price: Decimal, now: datetime) -> AlertDecision | None:
        pip_size: Decimal = Decimal(str(self._settings.get("pip_size_xauusd")))
        for _ in range(3):
            with self._session_factory() as session:
                alert = repo.get_alert(session, alert_id)
                if alert is None:
                    return None
                snapshot = AlertSnapshot(
                    target_price=Decimal(alert.target_price),
                    direction=Direction(alert.direction),
                    proximity_pips=Decimal(alert.proximity_pips),
                    status=AlertStatus(alert.status),
                    enabled=bool(alert.enabled),
                    proximity_sent_at=alert.proximity_sent_at,
                    triggered_at=alert.triggered_at,
                )
                decision = evaluate_alert(snapshot, price, pip_size, now)
                if decision.action == AlertAction.NONE:
                    if alert.enabled and alert.status in ACTIVE_STATUSES:
                        repo.touch_alert_check(session, alert_id, price, now)
                        session.commit()
                    return decision

                result = session.execute(
                    update(Alert)
                    .where(
                        Alert.id == alert_id,
                        Alert.status == alert.status,
                        Alert.version == alert.version,
                    )
                    .values(
                        status=decision.new_status.value,
                        proximity_sent_at=decision.proximity_sent_at,
                        triggered_at=decision.triggered_at,
                        last_price=price,
                        last_checked_at=now,
                        version=alert.version + 1,
                        updated_at=now,
                    )
                )
                if result.rowcount != 1:
                    session.rollback()
                    continue  # optimistic lock conflict: re-read and re-evaluate

                disclaimer = str(self._settings.get("disclaimer_text"))
                if decision.action == AlertAction.PROXIMITY:
                    distance = decision.distance_pips or compute_distance_pips(
                        snapshot.target_price, price, pip_size
                    )
                    text = self._messages.proximity(
                        alert=alert, price=price, distance_pips=distance, disclaimer=disclaimer
                    )
                    kind = OutboxKind.PROXIMITY
                    event_type = EventType.ALERT_PROXIMITY_EVENT.value
                    event_message = f"هشدار نزدیکی #{alert_id} صف ارسال شد (قیمت {price})"
                else:
                    text = self._messages.triggered(alert=alert, disclaimer=disclaimer)
                    kind = OutboxKind.TRIGGERED
                    event_type = EventType.ALERT_TRIGGERED_EVENT.value
                    event_message = f"هشدار اصلی #{alert_id} فعال شد (قیمت {price})"

                self._notifier.enqueue(
                    session,
                    chat_id=alert.owner_chat_id,
                    payload={"text": text, "parse_mode": "HTML"},
                    kind=kind,
                    alert_id=alert_id,
                    now=now,
                )
                repo.record_event(
                    session,
                    event_type=event_type,
                    message=event_message,
                    actor="system",
                    payload={
                        "alert_id": alert_id,
                        "price": str(price),
                        "target_price": str(snapshot.target_price),
                        "direction": snapshot.direction.value,
                        "new_status": decision.new_status.value,
                    },
                    created_at=now,
                )
                session.commit()
                self._events.log(
                    event_type, event_message, actor="system", alert_id=alert_id, persist=False
                )
                return decision
        return None

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _owned(session: Session, alert_id: int, actor_chat_id: int, is_admin: bool) -> Alert:
        alert = repo.get_alert(session, alert_id)
        if alert is None or (alert.owner_chat_id != actor_chat_id and not is_admin):
            raise NotFoundError("هشدار مورد نظر پیدا نشد.")
        return alert
