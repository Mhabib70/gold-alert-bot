"""Integration tests for bot flows: conversation state, menus, admin settings, alert CRUD."""

from __future__ import annotations

import json
from decimal import Decimal

from sqlalchemy import select

from app.infrastructure.db import repositories as repo
from app.infrastructure.db.models import Alert
from tests.conftest import (
    DISCLAIMER,
    FakeClock,
    FakeSource,
    build_test_container,
    click,
    run_wizard,
    send_text,
)


def state_of(container, chat_id: int):
    with container.session_factory() as session:
        return repo.get_conversation(session, chat_id)


def all_alerts(container) -> list[Alert]:
    with container.session_factory() as session:
        return list(session.scalars(select(Alert).order_by(Alert.id)))


def setup(tmp_path, price="3570.00", **env):
    clock = FakeClock()
    source = FakeSource("twelvedata", price, clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock, env_overrides=env)
    c.prices.fetch_and_store(force=True)
    return c, clock, source


class TestConversationState:
    def test_wizard_state_survives_restart(self, tmp_path):
        clock = FakeClock()
        source = FakeSource("twelvedata", "3570.00", clock)
        c1 = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
        c1.prices.fetch_and_store(force=True)
        send_text(c1, 111, "/add_alert")
        send_text(c1, 111, "3581.40")
        assert state_of(c1, 111).step == "direction"

        # "restart": new container on the same DB
        c2 = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock)
        click(c2, 111, "wiz:dir:SELL")
        assert state_of(c2, 111).step == "main_title"
        click(c2, 111, "wiz:mt:none")
        click(c2, 111, "wiz:st:none")
        click(c2, 111, "wiz:pips:2")
        click(c2, 111, "wiz:en:1")
        click(c2, 111, "wiz:confirm")
        assert c2.alerts.list_alerts(111).total == 1
        assert state_of(c2, 111) is None

    def test_state_expires_after_inactivity_timeout(self, tmp_path):
        c, clock, _source = setup(tmp_path)
        send_text(c, 111, "/add_alert")
        assert state_of(c, 111) is not None
        clock.advance(601)
        send_text(c, 111, "3581.40")
        assert "به پایان رسید" in c.bale.last_text(111)
        assert state_of(c, 111) is None
        assert all_alerts(c) == []

    def test_unrelated_text_mid_wizard_reprompts_current_step(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        send_text(c, 111, "/add_alert")
        send_text(c, 111, "سلام خوبی؟")
        text = c.bale.last_text(111)
        assert "❌" in text and "قیمت هدف" in text
        assert state_of(c, 111).step == "target_price"
        send_text(c, 111, "3581.40")
        assert state_of(c, 111).step == "direction"

    def test_cancel_command_clears_state(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        send_text(c, 111, "/add_alert")
        send_text(c, 111, "/cancel")
        assert state_of(c, 111) is None
        assert "لغو شد" in c.bale.last_text(111)

    def test_duplicate_callback_is_ignored_and_always_answered(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        send_text(c, 111, "/add_alert")
        click(c, 111, "wiz:dir:SELL")
        edits_after_first = len(c.bale.edits)
        click(c, 111, "wiz:dir:SELL")  # double tap within the dedupe window
        assert len(c.bale.edits) == edits_after_first
        assert len(c.bale.answers) == 2
        assert "callback_duplicate" in [e.event_type for e in c.events.recent(10)]

    def test_callback_without_state_shows_expired_message(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        click(c, 111, "wiz:dir:SELL")
        assert "منقضی شده" in c.bale.edits[-1]["text"]


class TestCommands:
    def test_start_and_help_include_disclaimer(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        send_text(c, 111, "/start")
        start_text = c.bale.last_text(111)
        assert "سلام" in start_text and DISCLAIMER in start_text
        send_text(c, 111, "/help")
        help_text = c.bale.last_text(111)
        assert "راهنمای ربات" in help_text and DISCLAIMER in help_text

    def test_persian_keywords_work_like_commands(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        send_text(c, 111, "وضعیت قیمت")
        assert "وضعیت قیمت XAUUSD" in c.bale.last_text(111)
        send_text(c, 111, "لیست هشدارها")
        assert "هنوز هیچ هشداری ثبت نکرده‌اید" in c.bale.last_text(111)
        send_text(c, 111, "افزودن هشدار")
        assert state_of(c, 111).flow == "add_alert"

    def test_status_shows_price_source_and_health(self, tmp_path):
        c, _clock, _source = setup(tmp_path, price="3581.20")
        send_text(c, 111, "/status")
        text = c.bale.last_text(111)
        assert "3581.20" in text
        assert "twelvedata" in text
        assert "✅ سالم" in text
        assert "هشدارهای فعال شما: 0" in text

    def test_unknown_text_gets_fallback_menu(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        send_text(c, 111, "blah blah")
        assert "متوجه نشدم" in c.bale.last_text(111)

    def test_rate_limit_blocks_flood(self, tmp_path):
        c, _clock, _source = setup(tmp_path, user_rate_limit_per_min=3)
        for _ in range(3):
            send_text(c, 111, "/help")
        sent_before = len(c.bale.messages_to(111))
        send_text(c, 111, "/help")
        send_text(c, 111, "/help")
        messages = c.bale.messages_to(111)
        assert len(messages) == sent_before + 1  # only one warning
        assert "تعداد پیام‌های شما زیاد است" in messages[-1]


class TestAdminSettingsViaBot:
    def test_settings_menu_requires_admin(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        send_text(c, 111, "/settings")
        assert "⛔" in c.bale.last_text(111)
        click(c, 111, "menu:settings")
        assert "⛔" in c.bale.edits[-1]["text"]

    def test_admin_changes_numeric_setting_with_validation(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        click(c, 999, "menu:settings")
        assert "تنظیمات ربات" in c.bale.edits[-1]["text"]
        click(c, 999, "set:price_poll_interval_sec")
        assert "فاصلهٔ دریافت قیمت" in c.bale.edits[-1]["text"]
        assert state_of(c, 999).flow == "settings_set"

        send_text(c, 999, "3")  # below minimum -> rejected, state kept
        assert "❌" in c.bale.last_text(999)
        assert state_of(c, 999) is not None
        assert c.settings.get("price_poll_interval_sec") == 15

        send_text(c, 999, "30")
        assert c.settings.get("price_poll_interval_sec") == 30
        assert state_of(c, 999) is None
        assert any("تغییر کرد" in text for text in c.bale.messages_to(999))

    def test_admin_changes_choice_setting(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        click(c, 999, "set:choice:price_field:last")
        assert c.settings.get("price_field") == "last"
        assert "تنظیمات ربات" in c.bale.edits[-1]["text"]

    def test_admin_defaults_submenu(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        click(c, 999, "set:defaults_menu")
        assert "متن‌های پیش‌فرض" in c.bale.edits[-1]["text"]
        click(c, 999, "set:default_sub_title")
        send_text(c, 999, "هشدار جدید طلا")
        assert c.settings.get("default_sub_title") == "هشدار جدید طلا"

    def test_admin_manages_admins(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        click(c, 999, "admins:list")
        assert "999 (اصلی — از ENV)" in c.bale.edits[-1]["text"]
        click(c, 999, "admins:add")
        send_text(c, 999, "abc")
        assert "❌" in c.bale.last_text(999)
        send_text(c, 999, "12345")
        assert c.admins.is_admin(12345) is True
        assert "12345" in c.bale.last_text(999)
        click(c, 999, "admins:remove:12345")
        assert c.admins.is_admin(12345) is False
        click(c, 999, "admins:remove:999")
        assert "قابل حذف نیست" in c.bale.edits[-1]["text"]

    def test_admin_logs_and_source_test(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        click(c, 999, "logs:show")
        assert "آخرین رویدادها" in c.bale.edits[-1]["text"]
        click(c, 999, "src:test")
        text = c.bale.edits[-1]["text"]
        assert "نتیجهٔ تست منابع قیمت" in text and "twelvedata" in text


class TestAlertCrudViaBot:
    def test_list_edit_toggle_and_delete_flow(self, tmp_path):
        c, clock, source = setup(tmp_path, price="3570.00")
        run_wizard(c, 111, target="3581.40", direction="SELL", pips="2")
        alert = c.alerts.list_alerts(111).items[0]
        assert alert.status == "pending"

        click(c, 111, "menu:alerts:0")
        assert f"#{alert.id}" in c.bale.edits[-1]["text"]
        assert c.bale.edits[-1]["reply_markup"] is not None

        click(c, 111, f"alert:view:{alert.id}")
        view_text = c.bale.edits[-1]["text"]
        assert "قیمت هدف: 3581.40" in view_text and "⏳ در انتظار" in view_text

        # edit target price (text input)
        click(c, 111, f"alert:edit:{alert.id}:target_price")
        assert state_of(c, 111).flow == "edit_alert"
        send_text(c, 111, "0")
        assert "❌" in c.bale.last_text(111)
        assert state_of(c, 111) is not None
        send_text(c, 111, "3581.50")
        assert state_of(c, 111) is None
        updated = c.alerts.get_alert(alert.id)
        assert Decimal(str(updated.target_price)) == Decimal("3581.50")

        # edit direction with buttons
        click(c, 111, f"alert:edit:{alert.id}:direction")
        click(c, 111, f"alert:editv:{alert.id}:BUY")
        assert c.alerts.get_alert(alert.id).direction == "BUY"

        # toggle
        click(c, 111, f"alert:toggle:{alert.id}")
        assert c.alerts.get_alert(alert.id).status == "disabled"
        assert "غیرفعال شد" in c.bale.edits[-1]["text"]

        # delete: two-step confirmation
        click(c, 111, f"alert:delete:{alert.id}")
        assert "مطمئن هستید" in c.bale.edits[-1]["text"]
        click(c, 111, f"alert:delete_no:{alert.id}")
        assert c.alerts.get_alert(alert.id) is not None
        click(c, 111, f"alert:delete:{alert.id}")
        click(c, 111, f"alert:delete_yes:{alert.id}")
        assert c.alerts.get_alert(alert.id) is None
        assert "حذف شد" in c.bale.edits[-1]["text"]

    def test_edit_title_and_proximity_via_text(self, tmp_path):
        c, _clock, _source = setup(tmp_path, price="3570.00")
        run_wizard(c, 111, target="3581.40", direction="SELL", pips="2")
        alert = c.alerts.list_alerts(111).items[0]

        click(c, 111, f"alert:edit:{alert.id}:main_title")
        send_text(c, 111, "سطح کلیدی طلا")
        assert c.alerts.get_alert(alert.id).main_title == "سطح کلیدی طلا"

        click(c, 111, f"alert:edit:{alert.id}:proximity_pips")
        send_text(c, 111, "7.5")
        assert Decimal(str(c.alerts.get_alert(alert.id).proximity_pips)) == Decimal("7.5")

        click(c, 111, f"alert:edit:{alert.id}:sub_title")
        send_text(c, 111, "بدون عنوان")
        assert c.alerts.get_alert(alert.id).sub_title == ""

    def test_admin_can_list_all_alerts(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        run_wizard(c, 111, target="3581.40", direction="SELL", pips="2")
        click(c, 999, "alert:all:0")
        text = c.bale.edits[-1]["text"]
        assert "همهٔ هشدارها" in text and "کاربر 111" in text
        click(c, 111, "alert:all:0")
        assert "⛔" in c.bale.edits[-1]["text"]
