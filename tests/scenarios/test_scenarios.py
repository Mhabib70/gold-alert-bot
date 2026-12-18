"""End-to-end scenario tests (the 17 mandatory scenarios from the specification).

Everything runs against an in-memory/temporary SQLite database with fake Bale
client and fake price sources: no network access, no real token.
"""

from __future__ import annotations

import json
from decimal import Decimal

from sqlalchemy import select

from app.infrastructure.db import repositories as repo
from app.infrastructure.db.models import Alert, OutboxMessage
from app.infrastructure.price_sources.base import PriceSourceError
from tests.conftest import (
    DISCLAIMER,
    PROXIMITY_SAMPLE_BODY,
    TRIGGERED_SAMPLE_BODY,
    FakeClock,
    FakeSource,
    build_test_container,
    click,
    run_wizard,
    send_text,
)


def outbox_rows(container) -> list[OutboxMessage]:
    with container.session_factory() as session:
        return list(session.scalars(select(OutboxMessage).order_by(OutboxMessage.id)))


def event_types(container) -> list[str]:
    with container.session_factory() as session:
        return [row.event_type for row in repo.list_events(session, limit=300)]


def state_of(container, chat_id: int):
    with container.session_factory() as session:
        return repo.get_conversation(session, chat_id)


def all_alerts(container) -> list[Alert]:
    with container.session_factory() as session:
        return list(session.scalars(select(Alert).order_by(Alert.id)))


def tick(container, clock, source: FakeSource | None, price: str | None = None):
    """Advance time, optionally change the price, fetch and evaluate."""
    clock.advance(20)
    if source is not None and price is not None:
        source.set_price(price)
    result = container.prices.fetch_and_store()
    if result.fresh and result.ok:
        container.alerts.evaluate_all(result.price, clock())
    return result


# --------------------------------------------------------------------------- 1 & 2
def test_scenario_01_sell_proximity_alert_exact_text(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3581.20", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)

    run_wizard(c, 111, target="3581.40", direction="SELL", main_title="none", sub_title="none", pips="2", enabled="1")
    alert = c.alerts.list_alerts(111).items[0]
    assert alert.status == "proximity_sent"
    assert Decimal(str(alert.target_price)) == Decimal("3581.40")
    assert alert.direction == "SELL"
    assert alert.main_title == "" and alert.sub_title == ""

    assert c.notifier.process_outbox() == 1
    messages = c.bale.proximity_messages(111)
    assert messages == [f"{PROXIMITY_SAMPLE_BODY}\n\n{DISCLAIMER}"]


def test_scenario_02_price_reaching_target_sends_exact_main_alert(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3581.20", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)
    run_wizard(c, 111, target="3581.40", direction="SELL", pips="2")
    c.notifier.process_outbox()

    result = tick(c, clock, source, "3581.40")
    assert result.ok
    assert c.notifier.process_outbox() == 1

    messages = c.bale.triggered_messages(111)
    expected_body = TRIGGERED_SAMPLE_BODY.replace("3710.25", "3581.40")
    assert messages == [f"{expected_body}\n\n{DISCLAIMER}"]
    alert = c.alerts.list_alerts(111).items[0]
    assert alert.status == "triggered"
    assert alert.triggered_at == clock()
    assert alert.proximity_sent_at is not None
    assert Decimal(str(alert.last_price)) == Decimal("3581.40")


def test_scenario_02b_main_alert_with_title_and_target_3710_25(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3710.30", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)
    run_wizard(c, 111, target="3710.25", direction="SELL", main_title="0", sub_title="none", pips="2")
    c.notifier.process_outbox()
    messages = c.bale.triggered_messages(111)
    assert len(messages) == 1
    assert messages[0] == f"سیگنال طلا\n{TRIGGERED_SAMPLE_BODY}\n\n{DISCLAIMER}"


# --------------------------------------------------------------------------- 3
def test_scenario_03_no_resend_after_triggered(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3581.20", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)
    run_wizard(c, 111, target="3581.40", direction="SELL", pips="2")
    c.notifier.process_outbox()
    tick(c, clock, source, "3581.40")
    c.notifier.process_outbox()
    assert len(c.bale.triggered_messages(111)) == 1

    tick(c, clock, source, "3590.00")
    tick(c, clock, source, "3570.00")
    tick(c, clock, source, "3581.45")
    c.notifier.process_outbox()

    assert len(c.bale.triggered_messages(111)) == 1
    assert len(c.bale.proximity_messages(111)) == 1
    assert len(c.bale.alert_messages(111)) == 2
    assert len(outbox_rows(c)) == 2
    assert c.alerts.list_alerts(111).items[0].status == "triggered"


# --------------------------------------------------------------------------- 4
def test_scenario_04_disabled_alert_sends_nothing(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3581.20", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)

    run_wizard(c, 111, target="3581.40", direction="SELL", pips="2", enabled="0")
    alert = c.alerts.list_alerts(111).items[0]
    assert alert.status == "disabled" and alert.enabled is False
    tick(c, clock, source, "3581.50")
    c.notifier.process_outbox()
    assert c.bale.alert_messages(111) == []

    # disabling an active alert also stops alerts
    clock2 = FakeClock()
    source2 = FakeSource("twelvedata", "3570.00", clock2)
    c2 = build_test_container(tmp_path / "second", sources={"twelvedata": source2}, clock=clock2)
    c2.prices.fetch_and_store(force=True)
    run_wizard(c2, 222, target="3581.40", direction="SELL", pips="2", enabled="1")
    pending = c2.alerts.list_alerts(222).items[0]
    assert pending.status == "pending"
    click(c2, 222, f"alert:toggle:{pending.id}")
    assert c2.alerts.get_alert(pending.id).status == "disabled"
    tick(c2, clock2, source2, "3581.50")
    c2.notifier.process_outbox()
    assert c2.bale.alert_messages(222) == []


# --------------------------------------------------------------------------- 5
def test_scenario_05_all_sources_fail_no_alert_logged_and_admin_notified(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3570.00", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)
    run_wizard(c, 111, target="3581.40", direction="SELL", pips="2")
    alert = c.alerts.list_alerts(111).items[0]
    assert alert.status == "pending"
    checked_before = alert.last_checked_at
    price_before = alert.last_price

    source.fail(PriceSourceError("all providers down"))
    result = tick(c, clock, None)
    assert result.ok is False
    assert c.notifier.process_outbox() == 1

    # no alert was sent and the alert state is untouched
    assert c.bale.alert_messages(111) == []
    alert = c.alerts.get_alert(alert.id)
    assert alert.status == "pending"
    assert alert.last_checked_at == checked_before
    assert alert.last_price == price_before

    # the failure is logged and the admin was notified
    types = event_types(c)
    assert "all_sources_failed" in types
    admin_messages = [m["text"] for m in c.bale.sent if m["chat_id"] == 999]
    assert len(admin_messages) == 1
    assert "دریافت قیمت ناموفق بود" in admin_messages[0]


# --------------------------------------------------------------------------- 6
def test_scenario_06_buy_alert_proximity_then_main(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3500.50", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)

    run_wizard(c, 111, target="3500.00", direction="BUY", pips="5")
    alert = c.alerts.list_alerts(111).items[0]
    assert alert.status == "proximity_sent"
    c.notifier.process_outbox()
    proximity = c.bale.proximity_messages(111)
    assert len(proximity) == 1
    assert "اقدام احتمالی : خرید (BUY) 🟢" in proximity[0]
    assert "فاصله تا سطح اصلی : 5 پیپ" in proximity[0]

    tick(c, clock, source, "3499.00")
    c.notifier.process_outbox()
    triggered = c.bale.triggered_messages(111)
    assert len(triggered) == 1
    assert "سیگنال معاملاتی فعال شد! 📈" in triggered[0]
    assert "اقدام معاملاتی : خرید (BUY) 🟢" in triggered[0]
    assert c.alerts.get_alert(alert.id).status == "triggered"


# --------------------------------------------------------------------------- 7
def test_scenario_07_price_jump_over_proximity_zone_only_main(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3570.00", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)
    run_wizard(c, 111, target="3581.40", direction="SELL", pips="2")
    alert = c.alerts.list_alerts(111).items[0]
    assert alert.status == "pending"

    tick(c, clock, source, "3581.50")  # jumps straight past the 2-pip zone to above target
    c.notifier.process_outbox()

    assert c.bale.proximity_messages(111) == []
    assert len(c.bale.triggered_messages(111)) == 1
    alert = c.alerts.get_alert(alert.id)
    assert alert.status == "triggered"
    assert alert.proximity_sent_at == clock()  # stamped so proximity can never be sent later
    assert len(outbox_rows(c)) == 1


# --------------------------------------------------------------------------- 8
def test_scenario_08_creation_when_main_condition_already_met_sends_immediately(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3600.00", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)

    run_wizard(c, 111, target="3590.00", direction="SELL", pips="2")
    alert = c.alerts.list_alerts(111).items[0]
    assert alert.status == "triggered"
    assert alert.triggered_at == clock()
    assert c.notifier.process_outbox() == 1
    assert len(c.bale.triggered_messages(111)) == 1
    assert c.bale.proximity_messages(111) == []


# --------------------------------------------------------------------------- 9
def test_scenario_09_created_without_valid_price_pending_until_first_valid_price(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3581.20", clock, error=PriceSourceError("down"))
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    assert c.prices.fetch_and_store(force=True).ok is False
    c.notifier.process_outbox()  # flush the admin failure notice

    run_wizard(c, 111, target="3581.40", direction="SELL", pips="2")
    alert = c.alerts.list_alerts(111).items[0]
    assert alert.status == "pending"
    assert c.bale.alert_messages(111) == []

    source.error = None  # provider recovers
    result = tick(c, clock, source, "3581.20")
    assert result.ok
    c.notifier.process_outbox()
    assert c.alerts.get_alert(alert.id).status == "proximity_sent"
    assert len(c.bale.proximity_messages(111)) == 1


# --------------------------------------------------------------------------- 10
def test_scenario_10_reactivation_after_triggered_evaluates_fresh(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3581.40", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)
    run_wizard(c, 111, target="3581.40", direction="SELL", pips="2")
    alert = c.alerts.list_alerts(111).items[0]
    assert alert.status == "triggered"
    c.notifier.process_outbox()
    assert len(c.bale.triggered_messages(111)) == 1

    tick(c, clock, source, "3570.00")  # far below target
    c.notifier.process_outbox()
    click(c, 111, f"alert:reactivate:{alert.id}")
    reactivated = c.alerts.get_alert(alert.id)
    assert reactivated.status == "pending"
    assert reactivated.triggered_at is None and reactivated.proximity_sent_at is None
    c.notifier.process_outbox()
    assert len(c.bale.alert_messages(111)) == 1  # nothing new yet

    tick(c, clock, source, "3581.20")
    c.notifier.process_outbox()
    assert len(c.bale.proximity_messages(111)) == 1  # proximity re-sent once

    tick(c, clock, source, "3581.45")
    c.notifier.process_outbox()
    assert len(c.bale.triggered_messages(111)) == 2  # main alert re-sent once
    assert c.alerts.get_alert(alert.id).status == "triggered"


# --------------------------------------------------------------------------- 11
def test_scenario_11_restart_between_state_change_and_delivery_no_duplicates(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3581.20", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)
    run_wizard(c, 111, target="3581.40", direction="SELL", pips="2")
    alert = c.alerts.list_alerts(111).items[0]
    assert alert.status == "proximity_sent"
    assert c.bale.alert_messages(111) == []  # crash before the outbox worker ran

    restarted_source = FakeSource("twelvedata", "3581.20", clock)
    restarted = build_test_container(tmp_path, sources={"twelvedata": restarted_source}, clock=clock)
    assert restarted.notifier.process_outbox() == 1
    assert len(restarted.bale.proximity_messages(111)) == 1
    assert len(outbox_rows(restarted)) == 1

    # evaluating the same price again after restart must not create a duplicate
    restarted.alerts.evaluate_all(Decimal("3581.20"), clock())
    assert len(outbox_rows(restarted)) == 1
    assert restarted.notifier.process_outbox() == 0
    assert restarted.alerts.get_alert(alert.id).status == "proximity_sent"

    # and the main alert still fires exactly once
    clock.advance(20)
    restarted_source.set_price("3581.45")
    result = restarted.prices.fetch_and_store(force=True)
    restarted.alerts.evaluate_all(result.price, clock())
    restarted.notifier.process_outbox()
    assert len(restarted.bale.triggered_messages(111)) == 1


# --------------------------------------------------------------------------- 12
def test_scenario_12_bale_failure_retries_with_backoff_without_losing_message(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3581.20", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)
    run_wizard(c, 111, target="3581.40", direction="SELL", pips="2")

    c.bale.fail_send = True
    assert c.notifier.process_outbox() == 1
    row = outbox_rows(c)[0]
    assert row.status == "queued" and row.attempts == 1
    assert c.bale.alert_messages(111) == []

    clock.advance(6)
    c.bale.fail_send = False
    assert c.notifier.process_outbox() == 1
    row = outbox_rows(c)[0]
    assert row.status == "sent" and row.attempts == 2
    assert len(c.bale.proximity_messages(111)) == 1


# --------------------------------------------------------------------------- 13
def test_scenario_13_failover_uses_second_source_and_logs_switch(tmp_path):
    clock = FakeClock()
    primary = FakeSource("twelvedata", "3578.00", clock)
    backup = FakeSource("yahoo", "3578.00", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": primary, "yahoo": backup}, clock=clock)
    first = c.prices.fetch_and_store(force=True)
    assert first.quote.source == "twelvedata"
    run_wizard(c, 111, target="3580.00", direction="SELL", pips="10")
    alert = c.alerts.list_alerts(111).items[0]
    assert alert.status == "pending"  # 3578.00 is 20 pips below 3580.00 -> outside 10 pips

    primary.fail(PriceSourceError("primary down"))
    result = tick(c, clock, None)
    assert result.ok and result.quote.source == "yahoo"
    assert result.price == Decimal("3578.00")  # anchored to the last trusted price
    assert "price_source_switched" in event_types(c)
    assert c.alerts.get_alert(alert.id).status == "pending"

    # The fallback source then moves 12 pips up: its move is tracked 1:1.
    backup.set_price("3579.20")
    clock.advance(16)
    result2 = tick(c, clock, None)
    assert result2.ok and result2.quote.source == "yahoo"
    assert result2.price == Decimal("3579.20")
    c.notifier.process_outbox()
    # 3579.20 is 8 pips below target 3580.00 -> proximity alert from the backup price
    assert c.alerts.get_alert(alert.id).status == "proximity_sent"
    assert len(c.bale.proximity_messages(111)) == 1


# --------------------------------------------------------------------------- 14
def test_scenario_14_unconfirmed_spike_is_not_accepted(tmp_path):
    clock = FakeClock()
    primary = FakeSource("twelvedata", "3581.20", clock)
    backup = FakeSource("yahoo", "3581.20", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": primary, "yahoo": backup}, clock=clock)
    c.prices.fetch_and_store(force=True)
    run_wizard(c, 111, target="3600.00", direction="SELL", pips="2")
    alert = c.alerts.list_alerts(111).items[0]
    assert alert.status == "pending"

    primary.set_price("4000.00")
    backup.fail(PriceSourceError("down"))
    result = tick(c, clock, None)
    assert result.ok is False
    assert c.alerts.get_alert(alert.id).status == "pending"
    assert "price_spike_unconfirmed" in event_types(c)
    c.notifier.process_outbox()
    assert c.bale.alert_messages(111) == []
    # only the admin failure notice was delivered (UI prompts to 111 are not alerts)
    notices = [m for m in c.bale.sent if "دریافت قیمت ناموفق بود" in m["text"]]
    assert [m["chat_id"] for m in notices] == [999]


# --------------------------------------------------------------------------- 15
def test_scenario_15_normal_user_cannot_access_settings_or_other_users_alerts(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3570.00", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)
    run_wizard(c, 111, target="3581.40", direction="SELL", pips="2", main_title="0")
    alert = c.alerts.list_alerts(111).items[0]

    send_text(c, 222, "/settings")
    assert "⛔" in c.bale.last_text(222)
    click(c, 222, "menu:settings")
    assert "⛔" in c.bale.edits[-1]["text"]
    click(c, 222, "set:price_poll_interval_sec")
    assert "⛔" in c.bale.edits[-1]["text"]
    click(c, 222, "src:test")
    assert "⛔" in c.bale.edits[-1]["text"]

    click(c, 222, f"alert:view:{alert.id}")
    text = c.bale.edits[-1]["text"]
    assert "پیدا نشد" in text and "3581.40" not in text
    click(c, 222, f"alert:delete_yes:{alert.id}")
    assert "پیدا نشد" in c.bale.edits[-1]["text"]
    assert c.alerts.get_alert(alert.id) is not None
    click(c, 222, f"alert:toggle:{alert.id}")
    assert c.alerts.get_alert(alert.id).enabled is True

    send_text(c, 222, "/alerts")
    assert "هنوز هیچ هشداری ثبت نکرده‌اید" in c.bale.last_text(222)
    assert c.settings.get("price_poll_interval_sec") == 15


# --------------------------------------------------------------------------- 16
def test_scenario_16_invalid_wizard_inputs_never_crash(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3570.00", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)

    send_text(c, 111, "/add_alert")
    assert state_of(c, 111).step == "target_price"

    for bad in ("abc", "-5", "20000", "0"):
        send_text(c, 111, bad)
        text = c.bale.last_text(111)
        assert "❌" in text and "قیمت هدف" in text
        assert state_of(c, 111).step == "target_price"
    send_text(c, 111, "3581.40")
    assert state_of(c, 111).step == "direction"

    clicks_before = len(c.bale.answers)
    click(c, 111, "wiz:dir:INVALID")
    assert "❌" in c.bale.edits[-1]["text"]
    assert state_of(c, 111).step == "direction"

    click(c, 111, "wiz:dir:SELL")
    assert state_of(c, 111).step == "main_title"
    click(c, 111, "wiz:mt:custom")
    assert state_of(c, 111).step == "main_title_input"
    send_text(c, 111, "x" * 101)
    assert "❌" in c.bale.last_text(111)
    assert state_of(c, 111).step == "main_title_input"
    send_text(c, 111, "سیگنال طلا")
    assert state_of(c, 111).step == "sub_title"

    click(c, 111, "wiz:st:none")
    assert state_of(c, 111).step == "proximity_pips"
    click(c, 111, "wiz:pips:custom")
    assert state_of(c, 111).step == "proximity_custom"
    for bad in ("0", "2000", "-3", "xyz"):
        send_text(c, 111, bad)
        assert "❌" in c.bale.last_text(111)
        assert state_of(c, 111).step == "proximity_custom"
    send_text(c, 111, "5")
    assert state_of(c, 111).step == "enabled"
    click(c, 111, "wiz:en:1")
    assert state_of(c, 111).step == "confirm"

    # unrelated text at the confirm step does not create anything
    send_text(c, 111, "هرچی")
    assert "تأیید و ثبت" in c.bale.last_text(111)
    assert len(all_alerts(c)) == 0

    click(c, 111, "wiz:confirm")
    alerts = all_alerts(c)
    assert len(alerts) == 1
    alert = alerts[0]
    assert Decimal(str(alert.target_price)) == Decimal("3581.40")
    assert Decimal(str(alert.proximity_pips)) == Decimal("5")
    assert alert.main_title == "سیگنال طلا"
    assert alert.sub_title == ""
    assert state_of(c, 111) is None
    # every callback got an answerCallbackQuery
    assert len(c.bale.answers) - clicks_before == 7


# --------------------------------------------------------------------------- 17
def test_scenario_17_two_users_interleaved_wizards_do_not_cross_talk(tmp_path):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3570.00", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
    c.prices.fetch_and_store(force=True)

    send_text(c, 111, "/add_alert")
    send_text(c, 222, "/add_alert")
    send_text(c, 111, "3581.40")
    send_text(c, 222, "3500.00")
    assert json.loads(state_of(c, 111).data_json)["target_price"] == "3581.40"
    assert json.loads(state_of(c, 222).data_json)["target_price"] == "3500.00"

    click(c, 111, "wiz:dir:SELL")
    click(c, 222, "wiz:dir:BUY")
    click(c, 111, "wiz:mt:none")
    click(c, 222, "wiz:mt:custom")
    send_text(c, 222, "سیگنال خرید")
    click(c, 111, "wiz:st:none")
    click(c, 222, "wiz:st:none")
    click(c, 111, "wiz:pips:2")
    click(c, 222, "wiz:pips:5")
    click(c, 111, "wiz:en:1")
    click(c, 222, "wiz:en:1")
    click(c, 111, "wiz:confirm")
    click(c, 222, "wiz:confirm")

    first = c.alerts.list_alerts(111).items[0]
    second = c.alerts.list_alerts(222).items[0]
    assert first.id != second.id
    assert first.owner_chat_id == 111 and second.owner_chat_id == 222
    assert first.direction == "SELL" and Decimal(str(first.target_price)) == Decimal("3581.40")
    assert Decimal(str(first.proximity_pips)) == Decimal("2") and first.main_title == ""
    assert second.direction == "BUY" and Decimal(str(second.target_price)) == Decimal("3500.00")
    assert Decimal(str(second.proximity_pips)) == Decimal("5") and second.main_title == "سیگنال خرید"
    assert state_of(c, 111) is None and state_of(c, 222) is None
