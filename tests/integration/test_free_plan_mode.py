"""Tests for the free-plan mode (keeps TwelveData usage inside the free quota)."""

from __future__ import annotations

from app.application.settings_service import FREE_PLAN_MIN_POLL_INTERVAL_SEC
from tests.conftest import build_test_container, click, send_text


def _last_text(c, chat_id=999):
    return c.bale.text_for(chat_id) if hasattr(c.bale, "text_for") else (
        c.bale.edits[-1]["text"] if c.bale.edits else c.bale.sent[-1]["text"]
    )


class TestFreePlanSettings:
    def test_enabled_by_default_forces_minimum_interval(self, tmp_path):
        c = build_test_container(
            tmp_path,
            sources={},
            env_overrides={"free_plan_mode": True, "price_poll_interval_sec": 15},
        )
        assert c.settings.get("free_plan_mode") is True
        assert c.settings.get("price_poll_interval_sec") == FREE_PLAN_MIN_POLL_INTERVAL_SEC
        assert c.settings.get_all()["price_poll_interval_sec"] == FREE_PLAN_MIN_POLL_INTERVAL_SEC

    def test_set_free_plan_bundles_interval(self, tmp_path):
        c = build_test_container(
            tmp_path,
            sources={},
            env_overrides={"free_plan_mode": False, "price_poll_interval_sec": 15},
        )
        assert c.settings.get("price_poll_interval_sec") == 15

        changes = c.settings.set_free_plan(True, actor=1)
        keys = {item["key"] for item in changes}
        assert keys == {"free_plan_mode", "price_poll_interval_sec"}
        assert c.settings.get("free_plan_mode") is True
        assert c.settings.get("price_poll_interval_sec") == 120

        # Turning it off keeps the safe interval untouched.
        changes_off = c.settings.set_free_plan(False, actor=1)
        assert [item["key"] for item in changes_off] == ["free_plan_mode"]
        assert c.settings.get("free_plan_mode") is False
        assert c.settings.get("price_poll_interval_sec") == 120

    def test_lowering_interval_auto_disables_free_mode(self, tmp_path):
        c = build_test_container(
            tmp_path, sources={}, env_overrides={"free_plan_mode": True, "price_poll_interval_sec": 120}
        )
        old, new = c.settings.set("price_poll_interval_sec", "15", actor=1)
        assert (old, new) == (120, 15)
        assert c.settings.get("free_plan_mode") is False
        assert c.settings.get("price_poll_interval_sec") == 15
        with c.session_factory() as session:
            events = c.events.recent(10)
        assert any("حالت رایگان" in e.message for e in events)

    def test_higher_interval_keeps_free_mode_on(self, tmp_path):
        c = build_test_container(
            tmp_path, sources={}, env_overrides={"free_plan_mode": True, "price_poll_interval_sec": 120}
        )
        c.settings.set("price_poll_interval_sec", "300", actor=1)
        assert c.settings.get("free_plan_mode") is True
        assert c.settings.get("price_poll_interval_sec") == 300

    def test_stored_value_is_ignored_while_free_mode_is_on(self, tmp_path):
        c = build_test_container(
            tmp_path, sources={}, env_overrides={"free_plan_mode": True, "price_poll_interval_sec": 15}
        )
        # Env says 15, but effective value stays safe while free mode is on.
        assert c.settings.get("price_poll_interval_sec") == 120
        c.settings.set_free_plan(True, actor=1)
        assert c.settings.get("price_poll_interval_sec") == 120


class TestFreePlanBotFlow:
    def test_settings_menu_shows_free_plan_status(self, tmp_path):
        c = build_test_container(
            tmp_path, sources={}, env_overrides={"free_plan_mode": True, "price_poll_interval_sec": 15}
        )
        send_text(c, 999, "/settings")
        text = _last_text(c, 999)
        assert "حالت رایگان: فعال" in text
        assert "720" in text
        assert "800" in text

    def test_settings_menu_warns_when_free_mode_off_with_short_interval(self, tmp_path):
        c = build_test_container(
            tmp_path, sources={}, env_overrides={"free_plan_mode": False, "price_poll_interval_sec": 15}
        )
        send_text(c, 999, "/settings")
        text = _last_text(c, 999)
        assert "حالت رایگان: غیرفعال" in text
        assert "پلن پولی" in text

    def test_free_plan_button_enables_and_locks_interval(self, tmp_path):
        c = build_test_container(
            tmp_path, sources={}, env_overrides={"free_plan_mode": False, "price_poll_interval_sec": 15}
        )
        click(c, 999, "menu:settings")
        click(c, 999, "set:free_plan_mode")
        prompt = _last_text(c, 999)
        assert "حالت رایگان" in prompt and "پلن پولی" in prompt

        click(c, 999, "set:choice:free_plan_mode:1")
        assert c.settings.get("free_plan_mode") is True
        assert c.settings.get("price_poll_interval_sec") == 120
        note = _last_text(c, 999)
        assert "حالت رایگان فعال شد" in note
        assert "120" in note

    def test_manual_short_interval_warns_and_disables_free_mode(self, tmp_path):
        c = build_test_container(
            tmp_path, sources={}, env_overrides={"free_plan_mode": True, "price_poll_interval_sec": 120}
        )
        click(c, 999, "set:price_poll_interval_sec")
        send_text(c, 999, "15")
        assert c.settings.get("free_plan_mode") is False
        assert c.settings.get("price_poll_interval_sec") == 15
        recent = c.bale.messages_to(999)[-4:]
        combined = "\n".join(recent)
        assert "پلن پولی" in combined
        assert "خاموش شد" in combined

    def test_turning_free_plan_off_with_safe_interval_has_no_warning(self, tmp_path):
        c = build_test_container(
            tmp_path, sources={}, env_overrides={"free_plan_mode": True, "price_poll_interval_sec": 120}
        )
        click(c, 999, "set:choice:free_plan_mode:0")
        assert c.settings.get("free_plan_mode") is False
        note = _last_text(c, 999)
        assert "حالت رایگان خاموش شد" in note
        assert "بیشتر است" not in note
