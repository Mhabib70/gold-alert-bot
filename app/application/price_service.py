"""Price acquisition: failover across sources, validation, caching and health tracking."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy.orm import Session, sessionmaker

from app.application.events import EventLogger
from app.application.settings_service import SettingsService
from app.config import Settings
from app.domain.enums import EventType, SourceStatus
from app.domain.models import PriceQuote
from app.domain.pricing import format_price, select_price, validate_quote
from app.domain.timeutils import ensure_utc, to_local, utcnow
from app.infrastructure.db import repositories as repo
from app.infrastructure.price_sources.base import (
    PriceSource,
    PriceSourceError,
    RateLimitError,
)

SYMBOL = "XAUUSD"

# Some free feeds are inherently delayed (Yahoo COMEX futures ~10 min); they get a
# larger staleness window so they still work as a fallback without disabling the
# strict freshness check for real-time sources.
SOURCE_STALE_TOLERANCE_SEC: dict[str, int] = {"yahoo": 900}
# After a source fails at the transport/API level, skip it for a short cooldown
# so one dead provider cannot slow down every poll cycle.
SOURCE_ERROR_COOLDOWN_MIN_SEC = 30
SOURCE_ERROR_COOLDOWN_MAX_SEC = 300


@dataclass
class SourceHealth:
    status: SourceStatus = SourceStatus.ERROR
    last_error: str | None = None
    last_success_at: datetime | None = None
    last_attempt_at: datetime | None = None


@dataclass
class PriceFetchResult:
    quote: PriceQuote | None
    price: Decimal | None
    reason: str = ""
    fresh: bool = False  # True when this call actually attempted a fetch
    source_statuses: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.quote is not None and self.price is not None


class PriceService:
    def __init__(
        self,
        sources: dict[str, PriceSource],
        env: Settings,
        settings_service: SettingsService,
        session_factory: sessionmaker[Session],
        events: EventLogger,
        *,
        notifier=None,  # NotificationService (duck-typed to avoid a circular import)
        clock=utcnow,
        sleeper=time.sleep,
    ) -> None:
        self._sources = dict(sources)
        self._env = env
        self._settings = settings_service
        self._session_factory = session_factory
        self._events = events
        self._notifier = notifier
        self._clock = clock
        self._sleeper = sleeper
        self._lock = threading.RLock()
        # Serialises network fetches without holding `_lock`, so readers
        # (status, get_valid_price, bot handlers) never block during a slow fetch.
        self._fetch_lock = threading.Lock()

        self._last_quote: PriceQuote | None = None
        self._last_valid_price: Decimal | None = None
        self._last_valid_at: datetime | None = None
        self._last_source: str | None = None
        self._last_attempt_at: datetime | None = None
        self._last_result: PriceFetchResult | None = None
        self._last_admin_notice_at: datetime | None = None
        self._pending_spike: tuple[Decimal, datetime, str] | None = None
        # Basis offset applied to the active source's raw price. When we fail over
        # to a lower-priority proxy (e.g. XAUT/USDT) the first fallback quote is
        # anchored to the last trusted price, so a different instrument basis
        # cannot cause false triggers; subsequent fallback moves are tracked 1:1.
        self._offset: Decimal = Decimal("0")
        self._last_raw_price: Decimal | None = None
        self._cooldown_until: dict[str, datetime] = {}
        self._configured_count = 0
        self._health: dict[str, SourceHealth] = {}

    def _stale_limit(self, source_name: str | None, base: int) -> int:
        return max(int(base), SOURCE_STALE_TOLERANCE_SEC.get(source_name or "", 0))

    def _cooldown_seconds(self) -> int:
        poll = int(self._settings.get("price_poll_interval_sec"))
        return max(SOURCE_ERROR_COOLDOWN_MIN_SEC, min(SOURCE_ERROR_COOLDOWN_MAX_SEC, poll * 4))

    def _set_cooldown(self, name: str, now: datetime) -> None:
        # With a single configured source there is nothing to fall back to, so keep
        # probing it every cycle to detect recovery as early as possible.
        if self._configured_count <= 1:
            return
        with self._lock:
            self._cooldown_until[name] = now + timedelta(seconds=self._cooldown_seconds())

    # ------------------------------------------------------------------ public API
    def fetch_and_store(self, *, force: bool = False) -> PriceFetchResult:
        """Fetch a fresh price if the poll interval elapsed, then store + return it.

        The network call runs outside ``self._lock``; a separate non-blocking
        ``_fetch_lock`` guarantees only one fetch is in flight at a time.
        """
        if self._cache_hit(force):
            with self._lock:
                assert self._last_result is not None
                return replace(self._last_result, fresh=False)
        if not self._fetch_lock.acquire(blocking=False):
            with self._lock:
                if self._last_result is not None:
                    return replace(self._last_result, fresh=False)
            return PriceFetchResult(None, None, "busy", False, {})
        try:
            if self._cache_hit(force):
                with self._lock:
                    assert self._last_result is not None
                    return replace(self._last_result, fresh=False)
            now = self._clock()
            with self._lock:
                self._last_attempt_at = now
            result = self._fetch(now)
            with self._lock:
                self._last_result = result
            return result
        finally:
            self._fetch_lock.release()

    def _cache_hit(self, force: bool) -> bool:
        if force:
            return False
        now = self._clock()
        interval = int(self._settings.get("price_poll_interval_sec"))
        with self._lock:
            return (
                self._last_result is not None
                and self._last_attempt_at is not None
                and (now - self._last_attempt_at).total_seconds() < interval
            )

    def get_valid_price(self, max_age_sec: int | None = None) -> tuple[PriceQuote, Decimal] | None:
        """Return the last quote only while it is still within the staleness window."""
        with self._lock:
            if self._last_quote is None or self._last_valid_price is None:
                return None
            stale_after = (
                max_age_sec
                if max_age_sec is not None
                else int(self._settings.get("price_stale_after_sec"))
            )
            # A quote stays usable at least until the next scheduled poll.
            interval = int(self._settings.get("price_poll_interval_sec"))
            stale_after = max(stale_after, interval + 30)
            stale_after = self._stale_limit(self._last_quote.source, stale_after)
            age = (self._clock() - ensure_utc(self._last_quote.timestamp)).total_seconds()
            if age > stale_after:
                return None
            return self._last_quote, self._last_valid_price

    def status(self) -> dict:
        with self._lock:
            health = {
                name: self._health.get(name, SourceHealth()) for name in self._all_names()
            }
            return {
                "price": self._last_valid_price,
                "raw_price": self._last_raw_price,
                "basis_offset": self._offset,
                "quote": self._last_quote,
                "source": self._last_source,
                "received_at": self._last_quote.timestamp if self._last_quote else None,
                "health": health,
            }

    def test_sources(self) -> list[dict]:
        """Probe every source once (used by the admin 'test sources' button)."""
        priority = list(self._settings.get("price_source_priority"))
        results: list[dict] = []
        for name in priority:
            source = self._sources.get(name)
            if source is None:
                continue
            started = time.monotonic()
            try:
                quote = source.fetch_quote(SYMBOL)
                validation = validate_quote(
                    quote,
                    now=self._clock(),
                    stale_after_sec=self._stale_limit(name, int(self._settings.get("price_stale_after_sec"))),
                    min_price=self._env.price_min,
                    max_price=self._env.price_max,
                    price_field=str(self._settings.get("price_field")),
                    reference_price=None,
                )
                if validation.valid and validation.price is not None:
                    results.append(
                        {
                            "name": name,
                            "ok": True,
                            "price": validation.price,
                            "error": "",
                            "latency_ms": int((time.monotonic() - started) * 1000),
                        }
                    )
                else:
                    results.append(
                        {
                            "name": name,
                            "ok": False,
                            "price": validation.price,
                            "error": validation.reason,
                            "latency_ms": int((time.monotonic() - started) * 1000),
                        }
                    )
            except PriceSourceError as exc:
                results.append(
                    {
                        "name": name,
                        "ok": False,
                        "price": None,
                        "error": str(exc),
                        "latency_ms": int((time.monotonic() - started) * 1000),
                    }
                )
        return results

    # ------------------------------------------------------------------ internals
    def _all_names(self) -> list[str]:
        ordered = list(self._settings.get("price_source_priority"))
        for name in self._sources:
            if name not in ordered:
                ordered.append(name)
        return ordered

    @staticmethod
    def _is_configured(source: PriceSource) -> bool:
        checker = getattr(source, "is_configured", None)
        return bool(checker()) if callable(checker) else True

    def _fetch(self, now: datetime) -> PriceFetchResult:
        priority: list[str] = list(self._settings.get("price_source_priority"))
        priority_rank = {name: index for index, name in enumerate(priority)}
        stale_after = int(self._settings.get("price_stale_after_sec"))
        price_field = str(self._settings.get("price_field"))
        spike_threshold: Decimal = Decimal(str(self._settings.get("spike_threshold_pct")))
        attempts = self._env.price_request_attempts
        reference = self._reference_price(now)
        reference_price = reference[0] if reference is not None else None
        configured_names = [
            name
            for name in priority
            if name in self._sources and self._is_configured(self._sources[name])
        ]
        # With a single configured source a >5% move can never be confirmed by a
        # second provider; it is confirmed by two consistent readings instead.
        single_source_mode = len(configured_names) <= 1
        with self._lock:
            self._configured_count = len(configured_names)

        suspect: tuple[PriceQuote, Decimal] | None = None
        only_stale = True
        statuses: dict[str, str] = {}
        any_configured = bool(configured_names)

        for name in priority:
            source = self._sources.get(name)
            if source is None:
                continue
            if not self._is_configured(source):
                # Skip sources without an API key silently (no retry/log spam).
                self._mark_error(name, "API key is not configured", now)
                statuses[name] = SourceStatus.ERROR.value
                only_stale = False
                continue
            with self._lock:
                cooldown_until = self._cooldown_until.get(name)
            if cooldown_until is not None and now < cooldown_until:
                statuses[name] = SourceStatus.ERROR.value
                only_stale = False
                continue
            quote = self._fetch_from_source(source, name, attempts, now)
            if quote is None:
                statuses[name] = self._health.get(name, SourceHealth()).status.value
                only_stale = only_stale and self._health.get(name, SourceHealth()).last_error == "stale price"
                continue

            validation = validate_quote(
                quote,
                now=now,
                stale_after_sec=self._stale_limit(name, stale_after),
                min_price=self._env.price_min,
                max_price=self._env.price_max,
                price_field=price_field,
                reference_price=reference_price,
                spike_threshold_pct=spike_threshold,
            )

            if validation.spike_suspected and validation.price is not None:
                self._store_snapshot(quote, now, is_valid=False, reason="abnormal price move")
                self._events.log(
                    EventType.PRICE_SPIKE_SUSPECTED.value,
                    f"{name}: price {format_price(validation.price)} deviates from last valid "
                    f"{format_price(reference_price)}",
                    level="WARNING",
                    payload={"source": name, "price": str(validation.price)},
                )
                if suspect is None:
                    suspect = (quote, validation.price)
                else:
                    first_price = suspect[1]
                    diff_pct = abs(validation.price - first_price) / first_price * Decimal("100")
                    if diff_pct <= spike_threshold:
                        return self._accept(
                            quote,
                            validation.price,
                            now,
                            statuses,
                            priority_rank=priority_rank,
                            spike_confirmed=True,
                        )
                if single_source_mode:
                    pending = self._pending_spike
                    if pending is not None:
                        prev_price, prev_at, _prev_source = pending
                        window = max(120, int(self._settings.get("price_poll_interval_sec")) * 4)
                        diff_pct = abs(validation.price - prev_price) / prev_price * Decimal("100")
                        if (now - prev_at).total_seconds() <= window and diff_pct <= spike_threshold:
                            return self._accept(
                                quote,
                                validation.price,
                                now,
                                statuses,
                                priority_rank=priority_rank,
                                spike_confirmed=True,
                            )
                    self._pending_spike = (validation.price, now, name)
                with self._lock:
                    self._health[name] = SourceHealth(
                        status=SourceStatus.ERROR,
                        last_error="spike unconfirmed",
                        last_success_at=self._health.get(name, SourceHealth()).last_success_at,
                        last_attempt_at=now,
                    )
                statuses[name] = SourceStatus.ERROR.value
                only_stale = False
                continue

            if not validation.valid or validation.price is None:
                self._store_snapshot(quote, now, is_valid=False, reason=validation.reason)
                if validation.stale:
                    self._events.log(
                        EventType.PRICE_STALE.value,
                        f"{name}: stale quote rejected ({validation.reason})",
                        level="WARNING",
                        payload={"source": name},
                    )
                    self._mark_error(name, "stale price", now)
                else:
                    self._events.log(
                        EventType.PRICE_INVALID.value,
                        f"{name}: invalid quote rejected ({validation.reason})",
                        level="WARNING",
                        payload={"source": name},
                    )
                    self._mark_error(name, validation.reason, now)
                    only_stale = False
                statuses[name] = SourceStatus.ERROR.value
                continue

            return self._accept(quote, validation.price, now, statuses, priority_rank=priority_rank)

        if suspect is not None:
            self._events.log(
                EventType.PRICE_SPIKE_UNCONFIRMED.value,
                "abnormal price move was not confirmed by a second source; rejected",
                level="ERROR",
            )

        if not any_configured:
            reason = "no_sources"
        elif only_stale:
            reason = "market_unavailable"
        else:
            reason = "all_sources_failed"

        if reason == "market_unavailable":
            self._events.log(
                EventType.MARKET_UNAVAILABLE.value,
                "all price sources returned stale quotes; market is unavailable, no alerts sent",
                level="WARNING",
                payload={"sources": statuses},
            )
        else:
            self._events.log(
                EventType.ALL_SOURCES_FAILED.value,
                "all price sources failed; no alerts sent",
                level="ERROR",
                payload={"sources": statuses},
            )
        self._notify_admins_failure(now, reason)
        return PriceFetchResult(None, None, reason, True, statuses)

    def _fetch_from_source(
        self, source: PriceSource, name: str, attempts: int, now: datetime
    ) -> PriceQuote | None:
        for attempt in range(1, attempts + 1):
            try:
                quote = source.fetch_quote(SYMBOL)
                return quote
            except RateLimitError as exc:
                self._mark_error(name, str(exc), now, status=SourceStatus.RATE_LIMITED)
                self._set_cooldown(name, now)
                self._events.log(
                    EventType.PRICE_RATE_LIMITED.value,
                    f"{name}: rate limited ({exc})",
                    level="WARNING",
                    payload={"source": name},
                )
                return None
            except PriceSourceError as exc:
                self._mark_error(name, str(exc), now)
                self._events.log(
                    EventType.PRICE_SOURCE_ERROR.value,
                    f"{name}: attempt {attempt} failed: {exc}",
                    level="WARNING",
                    payload={"source": name, "attempt": attempt},
                )
                if attempt < attempts:
                    self._sleeper(0.2 * attempt)
        self._set_cooldown(name, now)
        return None

    def _accept(
        self,
        quote: PriceQuote,
        price: Decimal,
        now: datetime,
        statuses: dict[str, str],
        *,
        priority_rank: dict[str, int] | None = None,
        spike_confirmed: bool = False,
    ) -> PriceFetchResult:
        raw_price = price
        with self._lock:
            previous_source = self._last_source
            previous_price = self._last_valid_price
            previous_health = self._health.get(quote.source, SourceHealth())
            if previous_source is None or previous_price is None:
                offset = Decimal("0")
            elif quote.source == previous_source:
                offset = self._offset
            else:
                ranks = priority_rank or {}
                old_rank = ranks.get(previous_source, 10**6)
                new_rank = ranks.get(quote.source, 10**6)
                if new_rank <= old_rank:
                    # Back on an equal/better source: trust its raw price again.
                    offset = Decimal("0")
                else:
                    # Failover to a lower-priority proxy: anchor its first quote to
                    # the last trusted price so basis differences cannot false-trigger.
                    candidate = previous_price - raw_price
                    tolerance = abs(raw_price) * Decimal("0.03")
                    offset = candidate if abs(candidate) <= tolerance else Decimal("0")
            price = raw_price + offset
            self._offset = offset
            self._last_raw_price = raw_price
            self._health[quote.source] = SourceHealth(
                status=SourceStatus.OK,
                last_error=None,
                last_success_at=now,
                last_attempt_at=now,
            )
            statuses[quote.source] = SourceStatus.OK.value
            self._last_quote = quote
            self._last_valid_price = price
            self._last_valid_at = now
            self._last_source = quote.source
            self._pending_spike = None
            self._cooldown_until.pop(quote.source, None)
        self._store_snapshot(quote, now, is_valid=True, price=raw_price)
        if spike_confirmed:
            self._events.log(
                EventType.PRICE_SPIKE_CONFIRMED.value,
                f"{quote.source}: abnormal move confirmed ({format_price(price)})",
                level="WARNING",
                payload={"source": quote.source, "price": str(price)},
            )
        if previous_source and previous_source != quote.source:
            self._events.log(
                EventType.PRICE_SOURCE_SWITCHED.value,
                f"price source switched from {previous_source} to {quote.source}"
                + (f" (basis adjusted {offset:+f})" if offset else ""),
                level="INFO",
                payload={
                    "from": previous_source,
                    "to": quote.source,
                    "raw_price": str(raw_price),
                    "adjusted_price": str(price),
                    "basis_offset": str(offset),
                },
            )
        elif previous_health.last_error:
            self._events.log(
                EventType.PRICE_SOURCE_SWITCHED.value,
                f"price source recovered: {quote.source}",
                level="INFO",
                payload={"to": quote.source, "recovered": True},
            )
        self._events.log(
            EventType.PRICE_FETCHED.value,
            f"price {format_price(price)} from {quote.source}",
            level="DEBUG",
            payload={
                "source": quote.source,
                "price": str(price),
                "raw_price": str(raw_price),
                "basis_offset": str(offset),
            },
        )
        return PriceFetchResult(quote, price, "", True, statuses)

    def _mark_error(
        self, name: str, error: str, now: datetime, *, status: SourceStatus = SourceStatus.ERROR
    ) -> None:
        with self._lock:
            previous = self._health.get(name, SourceHealth())
            self._health[name] = SourceHealth(
                status=status,
                last_error=error,
                last_success_at=previous.last_success_at,
                last_attempt_at=now,
            )

    def _store_snapshot(
        self,
        quote: PriceQuote,
        now: datetime,
        *,
        is_valid: bool,
        reason: str | None = None,
        price: Decimal | None = None,
    ) -> None:
        try:
            with self._session_factory() as session:
                repo.add_snapshot(
                    session,
                    source=quote.source,
                    received_at=now,
                    is_valid=is_valid,
                    reason=reason,
                    bid=quote.bid,
                    ask=quote.ask,
                    mid=quote.mid,
                    last=quote.last,
                )
                session.commit()
        except Exception as exc:  # noqa: BLE001 - diagnostics must not break price polling
            self._events.log(
                "price_snapshot_error", f"failed to store snapshot: {exc}", level="WARNING"
            )

    def _reference_price(self, now: datetime) -> tuple[Decimal, datetime] | None:
        """Return (last valid price, when it was recorded) or None if too old.

        Ignoring stale references prevents a permanent lock-out: after a long
        downtime a >5% move is not treated as a suspicious spike anymore.
        """
        max_age = int(self._settings.get("spike_reference_max_age_sec"))
        with self._lock:
            price = self._last_valid_price
            ref_at = self._last_valid_at
        if price is not None and ref_at is not None:
            if (now - ref_at).total_seconds() <= max_age:
                return price, ref_at
            return None
        try:
            with self._session_factory() as session:
                snapshot = repo.latest_valid_snapshot(session)
                if snapshot is None:
                    return None
                quote = PriceQuote(
                    source=snapshot.source,
                    symbol=SYMBOL,
                    timestamp=snapshot.received_at,
                    bid=snapshot.bid,
                    ask=snapshot.ask,
                    mid=snapshot.mid,
                    last=snapshot.last,
                )
                restored = select_price(quote, str(self._settings.get("price_field")))
                ref_at = ensure_utc(snapshot.received_at)
                if restored is None or (now - ref_at).total_seconds() > max_age:
                    return None
                with self._lock:
                    self._last_valid_price = restored
                    self._last_valid_at = ref_at
                return restored, ref_at
        except Exception:  # noqa: BLE001 - diagnostics must not break price polling
            return None

    def _notify_admins_failure(self, now: datetime, reason: str) -> None:
        if self._notifier is None:
            return
        cooldown = int(self._settings.get("admin_alert_cooldown_sec"))
        with self._lock:
            last = self._last_admin_notice_at
        if last is not None and (now - last).total_seconds() < cooldown:
            return
        tz_name = str(self._settings.get("timezone"))
        reason_fa = {
            "market_unavailable": "بازار در دسترس نیست (همهٔ قیمت‌ها قدیمی هستند)",
            "all_sources_failed": "همهٔ منابع قیمت خطا دادند",
            "no_sources": "هیچ منبع قیمتی پیکربندی نشده است",
        }.get(reason, reason)
        text = (
            "⚠️ دریافت قیمت ناموفق بود\n"
            f"علت: {reason_fa}\n"
            f"زمان: {to_local(now, tz_name)}\n"
            "هشدارها ارسال نمی‌شوند تا اولین قیمت معتبر دریافت شود."
        )
        try:
            self._notifier.enqueue_admin_notice(text, now=now)
        except Exception as exc:  # noqa: BLE001
            self._events.log(
                EventType.ADMIN_ACTION.value,
                f"failed to queue admin failure notice: {exc}",
                level="WARNING",
            )
            return
        with self._lock:
            self._last_admin_notice_at = now
