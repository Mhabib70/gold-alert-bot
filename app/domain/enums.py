"""Enumerations shared across the domain, application and infrastructure layers."""

from __future__ import annotations

from enum import Enum


class Direction(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class AlertStatus(str, Enum):
    PENDING = "pending"
    PROXIMITY_SENT = "proximity_sent"
    TRIGGERED = "triggered"
    DISABLED = "disabled"


class AlertAction(str, Enum):
    """What the evaluator decided to do for a single alert on a new price."""

    NONE = "none"
    PROXIMITY = "proximity"
    TRIGGERED = "triggered"


class OutboxKind(str, Enum):
    PROXIMITY = "proximity"
    TRIGGERED = "triggered"
    ADMIN_NOTICE = "admin_notice"


class OutboxStatus(str, Enum):
    QUEUED = "queued"
    SENDING = "sending"
    SENT = "sent"
    FAILED = "failed"


class SourceStatus(str, Enum):
    OK = "ok"
    ERROR = "error"
    RATE_LIMITED = "rate_limited"


class EventType(str, Enum):
    # service lifecycle
    SERVICE_STARTED = "service_started"
    SERVICE_STOPPED = "service_stopped"
    # price
    PRICE_FETCHED = "price_fetched"
    PRICE_SOURCE_SWITCHED = "price_source_switched"
    PRICE_SOURCE_ERROR = "price_source_error"
    PRICE_RATE_LIMITED = "price_rate_limited"
    PRICE_INVALID = "price_invalid"
    PRICE_STALE = "price_stale"
    PRICE_SPIKE_SUSPECTED = "price_spike_suspected"
    PRICE_SPIKE_CONFIRMED = "price_spike_confirmed"
    PRICE_SPIKE_UNCONFIRMED = "price_spike_unconfirmed"
    MARKET_UNAVAILABLE = "market_unavailable"
    ALL_SOURCES_FAILED = "all_sources_failed"
    # alerts
    ALERT_CREATED = "alert_created"
    ALERT_UPDATED = "alert_updated"
    ALERT_DELETED = "alert_deleted"
    ALERT_ENABLED = "alert_enabled"
    ALERT_DISABLED = "alert_disabled"
    ALERT_PROXIMITY_EVENT = "alert_proximity_event"
    ALERT_TRIGGERED_EVENT = "alert_triggered_event"
    # outbox
    OUTBOX_ENQUEUED = "outbox_enqueued"
    OUTBOX_SENT = "outbox_sent"
    OUTBOX_FAILED = "outbox_failed"
    OUTBOX_RETRY = "outbox_retry"
    # settings / admin
    SETTINGS_CHANGED = "settings_changed"
    ADMIN_ADDED = "admin_added"
    ADMIN_REMOVED = "admin_removed"
    ADMIN_ACTION = "admin_action"
    # bot
    USER_RATE_LIMITED = "user_rate_limited"
    CALLBACK_DUPLICATE = "callback_duplicate"
    # maintenance
    BACKUP_CREATED = "backup_created"
