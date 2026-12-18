"""Integration tests for PriceService: failover, retries, validation, spikes, caching."""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select

from app.domain.enums import EventType
from app.infrastructure.db import repositories as repo
from app.infrastructure.db.models import OutboxMessage, PriceSnapshot
from app.infrastructure.price_sources.base import PriceSourceError, RateLimitError
from tests.conftest import FakeClock, FakeSource, build_test_container


def events_of(container, event_type: str) -> list:
    with container.session_factory() as session:
        rows = repo.list_events(session, limit=200)
    return [row for row in rows if row.event_type == event_type]


def outbox_rows(container) -> list[OutboxMessage]:
    with container.session_factory() as session:
        return list(session.scalars(select(OutboxMessage).order_by(OutboxMessage.id)))


class TestFailover:
    def test_primary_success(self, tmp_path):
        clock = FakeClock()
        primary = FakeSource("twelvedata", "3581.20", clock)
        backup = FakeSource("yahoo", "3570.00", clock)
        c = build_test_container(tmp_path, sources={"twelvedata": primary, "yahoo": backup}, clock=clock)
        result = c.prices.fetch_and_store(force=True)
        assert result.ok and result.price == primary.price
        assert result.quote.source == "twelvedata"
        assert backup.calls == 0
        assert events_of(c, EventType.PRICE_FETCHED.value)

    def test_first_source_error_falls_back_to_second_and_logs_switch(self, tmp_path):
        clock = FakeClock()
        primary = FakeSource("twelvedata", "3581.20", clock)
        backup = FakeSource("yahoo", "3580.00", clock)
        c = build_test_container(tmp_path, sources={"twelvedata": primary, "yahoo": backup}, clock=clock)
        first = c.prices.fetch_and_store(force=True)
        assert first.quote.source == "twelvedata"

        clock.advance(20)
        primary.fail(PriceSourceError("boom"))
        second = c.prices.fetch_and_store()
        assert second.ok
        # Failover price is anchored to the last trusted price (no basis jump);
        # the raw backup quote is still visible in status.
        assert second.price == first.price
        assert second.quote.source == "yahoo"
        assert c.prices.status()["raw_price"] == backup.price
        assert primary.calls == 3  # 1 success + 2 failed attempts (default attempts = 2)
        assert events_of(c, EventType.PRICE_SOURCE_ERROR.value)
        switched = events_of(c, EventType.PRICE_SOURCE_SWITCHED.value)
        assert switched and "yahoo" in switched[0].message
        status = c.prices.status()
        assert status["health"]["twelvedata"].status.value == "error"
        assert status["health"]["yahoo"].status.value == "ok"

    def test_rate_limited_source_is_skipped(self, tmp_path):
        clock = FakeClock()
        primary = FakeSource("twelvedata", "3581.20", clock, error=RateLimitError("429"))
        backup = FakeSource("yahoo", "3580.00", clock)
        c = build_test_container(tmp_path, sources={"twelvedata": primary, "yahoo": backup}, clock=clock)
        result = c.prices.fetch_and_store(force=True)
        assert result.quote.source == "yahoo"
        assert primary.calls == 1  # no retry on rate limit
        assert c.prices.status()["health"]["twelvedata"].status.value == "rate_limited"
        assert events_of(c, EventType.PRICE_RATE_LIMITED.value)

    def test_retries_each_source_before_giving_up(self, tmp_path):
        clock = FakeClock()
        failing = FakeSource("twelvedata", "3581.20", clock, error=PriceSourceError("down"))
        c = build_test_container(tmp_path, sources={"twelvedata": failing}, clock=clock)
        result = c.prices.fetch_and_store(force=True)
        assert result.ok is False
        assert failing.calls == 2
        assert result.reason == "all_sources_failed"

    def test_all_sources_failed_notifies_admin_with_cooldown(self, tmp_path):
        clock = FakeClock()
        failing = FakeSource("twelvedata", "3581.20", clock, error=PriceSourceError("down"))
        c = build_test_container(tmp_path, sources={"twelvedata": failing}, clock=clock)
        result = c.prices.fetch_and_store(force=True)
        assert result.ok is False
        assert events_of(c, EventType.ALL_SOURCES_FAILED.value)

        notices = [row for row in outbox_rows(c) if row.kind == "admin_notice"]
        assert len(notices) == 1
        assert notices[0].chat_id == 999
        assert c.notifier.process_outbox() == 1
        assert "دریافت قیمت ناموفق بود" in c.bale.sent[-1]["text"]

        # within the 15-minute cooldown no second admin notice is queued
        clock.advance(20)
        c.prices.fetch_and_store(force=True)
        notices = [row for row in outbox_rows(c) if row.kind == "admin_notice"]
        assert len(notices) == 1

        # after the cooldown a new notice is queued
        clock.advance(901)
        c.prices.fetch_and_store(force=True)
        notices = [row for row in outbox_rows(c) if row.kind == "admin_notice"]
        assert len(notices) == 2

    def test_all_stale_quotes_mean_market_unavailable(self, tmp_path):
        clock = FakeClock()
        stale = FakeSource("twelvedata", "3581.20", clock, stale_seconds=600)
        c = build_test_container(tmp_path, sources={"twelvedata": stale}, clock=clock)
        result = c.prices.fetch_and_store(force=True)
        assert result.ok is False
        assert result.reason == "market_unavailable"
        assert events_of(c, EventType.MARKET_UNAVAILABLE.value)
        assert events_of(c, EventType.PRICE_STALE.value)

    def test_no_configured_sources(self, tmp_path):
        clock = FakeClock()
        c = build_test_container(tmp_path, sources={}, clock=clock)
        result = c.prices.fetch_and_store(force=True)
        assert result.ok is False
        assert result.reason == "no_sources"


class TestSpikeDetection:
    def _setup(self, tmp_path):
        clock = FakeClock()
        primary = FakeSource("twelvedata", "3581.20", clock)
        backup = FakeSource("yahoo", "3581.20", clock)
        c = build_test_container(tmp_path, sources={"twelvedata": primary, "yahoo": backup}, clock=clock)
        assert c.prices.fetch_and_store(force=True).ok
        clock.advance(20)
        return clock, primary, backup, c

    def test_unconfirmed_spike_is_rejected(self, tmp_path):
        clock, primary, backup, c = self._setup(tmp_path)
        primary.set_price("4000.00")
        backup.fail(PriceSourceError("down"))
        result = c.prices.fetch_and_store(force=True)
        assert result.ok is False
        assert events_of(c, EventType.PRICE_SPIKE_SUSPECTED.value)
        assert events_of(c, EventType.PRICE_SPIKE_UNCONFIRMED.value)
        # last valid price is still the old one
        assert c.prices.get_valid_price()[1] == Decimal("3581.20")

    def test_spike_confirmed_by_second_source_is_accepted(self, tmp_path):
        clock, primary, backup, c = self._setup(tmp_path)
        primary.set_price("4000.00")
        backup.set_price("4005.00")
        result = c.prices.fetch_and_store(force=True)
        assert result.ok is True
        assert result.quote.source == "yahoo"
        assert result.price == Decimal("4005.00")
        assert events_of(c, EventType.PRICE_SPIKE_CONFIRMED.value)

    def test_inconsistent_second_source_does_not_confirm(self, tmp_path):
        clock, primary, backup, c = self._setup(tmp_path)
        primary.set_price("4000.00")
        backup.set_price("5000.00")  # also abnormal and not close to 4000
        result = c.prices.fetch_and_store(force=True)
        assert result.ok is False


class TestCachingAndValidity:
    def test_success_is_cached_for_poll_interval(self, tmp_path):
        clock = FakeClock()
        source = FakeSource("twelvedata", "3581.20", clock)
        c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
        first = c.prices.fetch_and_store()
        assert first.fresh is True and first.ok
        second = c.prices.fetch_and_store()
        assert second.fresh is False and second.ok
        assert source.calls == 1
        clock.advance(16)
        third = c.prices.fetch_and_store()
        assert third.fresh is True
        assert source.calls == 2

    def test_force_bypasses_cache(self, tmp_path):
        clock = FakeClock()
        source = FakeSource("twelvedata", "3581.20", clock)
        c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
        c.prices.fetch_and_store()
        c.prices.fetch_and_store(force=True)
        assert source.calls == 2

    def test_valid_price_expires_after_staleness_window(self, tmp_path):
        clock = FakeClock()
        source = FakeSource("twelvedata", "3581.20", clock)
        c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
        assert c.prices.get_valid_price() is None
        c.prices.fetch_and_store(force=True)
        assert c.prices.get_valid_price()[1] == source.price
        clock.advance(61)
        assert c.prices.get_valid_price() is None

    def test_snapshots_are_stored_and_pruned(self, tmp_path):
        clock = FakeClock()
        source = FakeSource("twelvedata", "3581.20", clock)
        c = build_test_container(
            tmp_path,
            sources={"twelvedata": source},
            clock=clock,
            env_overrides={"price_snapshots_keep": 10},
        )
        for _ in range(15):
            c.prices.fetch_and_store(force=True)
            clock.advance(1)
        with c.session_factory() as session:
            pruned = repo.prune_snapshots(session, 10)
            session.commit()
            remaining = list(session.scalars(select(PriceSnapshot)))
        assert pruned == 5
        assert len(remaining) == 10

    def test_test_sources_reports_each_source(self, tmp_path):
        clock = FakeClock()
        good = FakeSource("twelvedata", "3581.20", clock)
        bad = FakeSource("alphavantage", None, clock, error=PriceSourceError("missing key"))
        c = build_test_container(tmp_path, sources={"twelvedata": good, "alphavantage": bad}, clock=clock)
        results = {item["name"]: item for item in c.prices.test_sources()}
        assert results["twelvedata"]["ok"] is True
        assert results["alphavantage"]["ok"] is False
        assert "missing key" in results["alphavantage"]["error"]


class TestStaleToleranceAndCooldown:
    def test_yahoo_gets_a_larger_staleness_window(self, tmp_path):
        clock = FakeClock()
        delayed_yahoo = FakeSource("yahoo", "3581.20", clock, stale_seconds=300)
        c = build_test_container(tmp_path, sources={"yahoo": delayed_yahoo}, clock=clock)
        result = c.prices.fetch_and_store(force=True)
        assert result.ok is True
        assert c.prices.get_valid_price()[1] == Decimal("3581.20")

    def test_realtime_source_still_rejects_old_quotes(self, tmp_path):
        clock = FakeClock()
        stale = FakeSource("goldapi_free", "3581.20", clock, stale_seconds=300)
        c = build_test_container(tmp_path, sources={"goldapi_free": stale}, clock=clock)
        result = c.prices.fetch_and_store(force=True)
        assert result.ok is False
        assert result.reason == "market_unavailable"

    def test_failed_source_is_skipped_during_cooldown_then_retried(self, tmp_path):
        clock = FakeClock()
        primary = FakeSource("goldapi_free", "3581.20", clock)
        backup = FakeSource("yahoo", "3580.00", clock)
        c = build_test_container(
            tmp_path, sources={"goldapi_free": primary, "yahoo": backup}, clock=clock
        )
        assert c.prices.fetch_and_store(force=True).quote.source == "goldapi_free"

        clock.advance(20)
        primary.fail(PriceSourceError("timeout"))
        result = c.prices.fetch_and_store(force=True)
        assert result.ok and result.quote.source == "yahoo"
        calls_after_failure = primary.calls

        # within cooldown the dead primary is skipped (no extra retries)
        clock.advance(20)
        result = c.prices.fetch_and_store(force=True)
        assert result.ok and result.quote.source == "yahoo"
        assert primary.calls == calls_after_failure

        # after cooldown the primary is probed again and recovers
        primary.error = None
        clock.advance(70)
        result = c.prices.fetch_and_store(force=True)
        assert result.ok and result.quote.source == "goldapi_free"
        assert primary.calls == calls_after_failure + 1


class TestSourceBasisAnchoring:
    def test_failover_to_lower_priority_source_is_anchored(self, tmp_path):
        clock = FakeClock()
        primary = FakeSource("twelvedata", "3672.17", clock)
        backup = FakeSource("okx_xaut", "3657.75", clock)
        c = build_test_container(
            tmp_path, sources={"twelvedata": primary, "okx_xaut": backup}, clock=clock
        )
        first = c.prices.fetch_and_store(force=True)
        assert first.ok and first.price == Decimal("3672.17")

        clock.advance(16)
        primary.fail(PriceSourceError("timeout"))
        failed_over = c.prices.fetch_and_store(force=True)
        assert failed_over.ok and failed_over.quote.source == "okx_xaut"
        # Anchored to the last trusted price instead of the raw XAUT quote.
        assert failed_over.price == Decimal("3672.17")
        assert c.prices.get_valid_price()[1] == Decimal("3672.17")

        # Subsequent moves of the fallback source are tracked 1:1.
        backup.set_price("3658.35")
        clock.advance(16)
        moved = c.prices.fetch_and_store(force=True)
        assert moved.price == Decimal("3672.77")

        # Back on the primary source: raw price is trusted again (no stale offset).
        primary.error = None
        primary.set_price("3672.50")
        clock.advance(70)  # past the source error cooldown
        recovered = c.prices.fetch_and_store(force=True)
        assert recovered.quote.source == "twelvedata"
        assert recovered.price == Decimal("3672.50")

    def test_failover_does_not_false_trigger_alert(self, tmp_path):
        clock = FakeClock()
        primary = FakeSource("twelvedata", "3672.17", clock)
        backup = FakeSource("okx_xaut", "3657.75", clock)
        c = build_test_container(
            tmp_path, sources={"twelvedata": primary, "okx_xaut": backup}, clock=clock
        )
        c.prices.fetch_and_store(force=True)
        alert = c.alerts.create_alert(
            owner_chat_id=777,
            target_price="3671.02",
            direction="BUY",
            proximity_pips="10",
        )
        assert alert.status == "pending"

        clock.advance(16)
        primary.fail(PriceSourceError("timeout"))
        result = c.prices.fetch_and_store(force=True)
        assert result.quote.source == "okx_xaut"
        # The proxy quote (3657.75) is far below the target, but after anchoring
        # the effective price is 3672.17, so the alert must NOT trigger.
        assert c.alerts.evaluate_all(result.price, now=clock()) == 0
        refreshed = c.alerts.get_alert(alert.id)
        assert refreshed.status == "pending"
        assert refreshed.triggered_at is None
