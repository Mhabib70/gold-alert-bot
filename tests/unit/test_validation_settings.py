"""Unit tests for input validation, settings service and admin service."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.application.errors import NotFoundError, ValidationError
from app.application.validation import (
    normalize_digits,
    parse_chat_id,
    parse_direction,
    parse_price,
    parse_proximity_pips,
    sanitize_title,
    validate_title,
)
from app.domain.enums import Direction
from app.infrastructure.db import repositories as repo
from tests.conftest import build_test_container


class TestParsing:
    def test_persian_digits_are_normalised(self):
        assert normalize_digits("۱۲۳۴۵۶۷۸۹۰") == "1234567890"
        assert normalize_digits("٣٥٨١") == "3581"

    def test_parse_price_accepts_dot_comma_and_persian(self):
        assert parse_price("3581.40", min_price=Decimal("100"), max_price=Decimal("10000")) == Decimal("3581.40")
        assert parse_price("3581,40", min_price=Decimal("100"), max_price=Decimal("10000")) == Decimal("3581.40")
        assert parse_price("3,581.40", min_price=Decimal("100"), max_price=Decimal("10000")) == Decimal("3581.40")
        assert parse_price("۳۵۸۱٫۴۰", min_price=Decimal("100"), max_price=Decimal("10000")) == Decimal("3581.40")

    def test_parse_price_rounds_to_two_decimals(self):
        assert parse_price("3581.456", min_price=Decimal("100"), max_price=Decimal("10000")) == Decimal("3581.46")

    @pytest.mark.parametrize("raw", ["abc", "-5", "0", "99.99", "10000.01", "", "1e3", "12.3.4"])
    def test_parse_price_rejects_invalid(self, raw):
        with pytest.raises(ValidationError):
            parse_price(raw, min_price=Decimal("100"), max_price=Decimal("10000"))

    def test_parse_proximity_pips(self):
        assert parse_proximity_pips("10") == Decimal("10.0")
        assert parse_proximity_pips("۲.۵") == Decimal("2.5")

    @pytest.mark.parametrize("raw", ["0", "-1", "1001", "abc", ""])
    def test_parse_proximity_pips_rejects_invalid(self, raw):
        with pytest.raises(ValidationError):
            parse_proximity_pips(raw)

    def test_parse_direction(self):
        assert parse_direction("BUY") == Direction.BUY
        assert parse_direction("خرید") == Direction.BUY
        assert parse_direction("🟢 خرید (BUY)") == Direction.BUY
        assert parse_direction("sell") == Direction.SELL
        assert parse_direction("فروش") == Direction.SELL

    def test_parse_direction_rejects_invalid(self):
        with pytest.raises(ValidationError):
            parse_direction("HOLD")

    def test_title_sanitisation_and_limits(self):
        assert sanitize_title("  a\x00b\nc\u200fd  ") == "abcd"
        assert len(validate_title("x" * 100)) == 100
        with pytest.raises(ValidationError):
            validate_title("x" * 101)
        assert validate_title(None) == ""

    def test_parse_chat_id(self):
        assert parse_chat_id("123456") == 123456
        assert parse_chat_id("۱۲۳۴۵۶") == 123456
        with pytest.raises(ValidationError):
            parse_chat_id("abc")
        with pytest.raises(ValidationError):
            parse_chat_id("12")


class TestSettingsService:
    def test_defaults_are_used_without_db_rows(self, tmp_path):
        c = build_test_container(tmp_path, sources={})
        assert c.settings.get("pip_size_xauusd") == Decimal("0.10")
        assert c.settings.get("price_field") == "mid"
        assert c.settings.get("timezone") == "Asia/Tehran"
        assert c.settings.get("price_source_priority")[0] == "twelvedata"
        assert c.settings.display("price_field") == "Mid"

    def test_set_and_get_override_defaults(self, tmp_path):
        c = build_test_container(tmp_path, sources={})
        old, new = c.settings.set("price_poll_interval_sec", "30", actor=123)
        assert (old, new) == (15, 30)
        assert c.settings.get("price_poll_interval_sec") == 30

    def test_values_persist_across_restart(self, tmp_path):
        c1 = build_test_container(tmp_path, sources={})
        c1.settings.set("price_source_priority", "yahoo, twelvedata", actor=1)
        c1.settings.set("default_proximity_pips", "7.5", actor=1)
        c2 = build_test_container(tmp_path, sources={})
        assert c2.settings.get("price_source_priority") == ["yahoo", "twelvedata"]
        assert c2.settings.get("default_proximity_pips") == Decimal("7.5")

    def test_settings_change_is_logged(self, tmp_path):
        c = build_test_container(tmp_path, sources={})
        c.settings.set("timezone", "UTC", actor=555)
        with c.session_factory() as session:
            events = repo.list_events(session, limit=5)
        match = [e for e in events if e.event_type == "settings_changed"]
        assert match and match[0].actor == "555"
        assert "UTC" in (match[0].payload_json or "")

    @pytest.mark.parametrize(
        "key,value",
        [
            ("price_poll_interval_sec", "3"),
            ("price_poll_interval_sec", "abc"),
            ("default_proximity_pips", "-2"),
            ("pip_size_xauusd", "0"),
            ("price_field", "open"),
            ("price_source_priority", "foo,bar"),
            ("price_source_priority", ""),
            ("timezone", "Invalid/Zone"),
            ("default_main_title", "x" * 101),
            ("disclaimer_text", ""),
            ("web_panel_enabled", "maybe"),
        ],
    )
    def test_invalid_values_are_rejected(self, tmp_path, key, value):
        c = build_test_container(tmp_path, sources={})
        before = c.settings.get(key)
        with pytest.raises(ValidationError):
            c.settings.set(key, value, actor=1)
        assert c.settings.get(key) == before

    def test_bool_and_choice_coercion(self, tmp_path):
        c = build_test_container(tmp_path, sources={})
        c.settings.set("web_panel_enabled", "فعال", actor=1)
        assert c.settings.get("web_panel_enabled") is True
        assert c.settings.display("web_panel_enabled") == "فعال"
        c.settings.set("price_field", "last", actor=1)
        assert c.settings.get("price_field") == "last"
        assert c.settings.display("price_field") == "Last"


class TestAdminService:
    def test_env_admin_is_recognised(self, tmp_path):
        c = build_test_container(tmp_path, sources={})
        assert c.admins.is_admin(999) is True
        assert c.admins.is_admin(12345) is False
        assert c.admins.all_admin_ids() == [999]

    def test_add_and_remove_db_admin(self, tmp_path):
        c = build_test_container(tmp_path, sources={})
        c.admins.add_admin(12345, actor=999)
        assert c.admins.is_admin(12345) is True
        assert c.admins.is_admin(1, user_id=12345) is True
        assert 12345 in c.admins.all_admin_ids()
        c.admins.remove_admin(12345, actor=999)
        assert c.admins.is_admin(12345) is False
        with pytest.raises(NotFoundError):
            c.admins.remove_admin(12345, actor=999)

    def test_env_admin_cannot_be_removed_and_is_not_duplicated(self, tmp_path):
        c = build_test_container(tmp_path, sources={})
        with pytest.raises(ValidationError):
            c.admins.remove_admin(999, actor=999)
        with pytest.raises(ValidationError):
            c.admins.add_admin(999, actor=999)

    def test_duplicate_admin_rejected(self, tmp_path):
        c = build_test_container(tmp_path, sources={})
        c.admins.add_admin(12345, actor=999)
        with pytest.raises(ValidationError):
            c.admins.add_admin(12345, actor=999)
