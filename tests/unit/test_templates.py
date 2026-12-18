"""Unit tests for the exact message templates."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

from app.domain.enums import Direction
from app.interfaces.bot import templates
from tests.conftest import DISCLAIMER, PROXIMITY_SAMPLE_BODY, TRIGGERED_SAMPLE_BODY


class TestProximityMessage:
    def test_matches_reference_sample_exactly(self):
        body = templates.format_proximity_body(
            sub_title="",
            price=Decimal("3581.20"),
            target_price=Decimal("3581.40"),
            distance_pips=Decimal("2.0"),
            direction=Direction.SELL,
        )
        assert body == PROXIMITY_SAMPLE_BODY

    def test_distance_two_point_five_shows_single_decimal(self):
        body = templates.format_proximity_body(
            sub_title="",
            price=Decimal("3581.15"),
            target_price=Decimal("3581.40"),
            distance_pips=Decimal("2.5"),
            direction=Direction.SELL,
        )
        assert "فاصله تا سطح اصلی : 2.5 پیپ" in body

    def test_buy_direction_rendering(self):
        body = templates.format_proximity_body(
            sub_title="",
            price=Decimal("3500.50"),
            target_price=Decimal("3500.00"),
            distance_pips=Decimal("5.0"),
            direction=Direction.BUY,
        )
        assert "اقدام احتمالی : خرید (BUY) 🟢" in body
        assert "قیمت فعلی : 3500.50" in body
        assert "سطح هشدار اصلی : 3500.00" in body
        assert "فاصله تا سطح اصلی : 5 پیپ" in body

    def test_sub_title_is_first_line(self):
        body = templates.format_proximity_body(
            sub_title="هشدار قیمت طلا",
            price=Decimal("3581.20"),
            target_price=Decimal("3581.40"),
            distance_pips=Decimal("2.0"),
            direction=Direction.SELL,
        )
        assert body.splitlines()[0] == "هشدار قیمت طلا"
        assert body.splitlines()[1] == "⚠️ هشدار نزدیک شدن به سیگنال ⚠️"
        assert body.endswith("منتظر رسیدن قیمت به سطح اصلی باشید. ⏳")

    def test_special_characters_in_title_are_escaped(self):
        body = templates.format_proximity_body(
            sub_title="<b>طلا & تست</b>",
            price=Decimal("3581.20"),
            target_price=Decimal("3581.40"),
            distance_pips=Decimal("2.0"),
            direction=Direction.SELL,
        )
        assert body.splitlines()[0] == "&lt;b&gt;طلا &amp; تست&lt;/b&gt;"


class TestTriggeredMessage:
    def test_matches_reference_sample_exactly(self):
        body = templates.format_triggered_body(
            main_title="", target_price=Decimal("3710.25"), direction=Direction.SELL
        )
        assert body == TRIGGERED_SAMPLE_BODY

    def test_buy_direction_rendering(self):
        body = templates.format_triggered_body(
            main_title="", target_price=Decimal("3500"), direction=Direction.BUY
        )
        assert body == (
            "سیگنال معاملاتی فعال شد! 📈\n"
            "قیمت اونس به سطح هشدار 3500.00 رسید. ⚠️\n"
            "اقدام معاملاتی : خرید (BUY) 🟢"
        )

    def test_main_title_is_first_line_and_escaped(self):
        body = templates.format_triggered_body(
            main_title="سیگنال <طلا>", target_price=Decimal("3710.25"), direction=Direction.SELL
        )
        assert body.splitlines()[0] == "سیگنال &lt;طلا&gt;"
        assert body.splitlines()[1] == "سیگنال معاملاتی فعال شد! 📉"


class TestFullMessagesAndBuilder:
    def test_proximity_message_ends_with_disclaimer(self):
        message = templates.build_proximity_message(
            sub_title="",
            price=Decimal("3581.20"),
            target_price=Decimal("3581.40"),
            distance_pips=Decimal("2.0"),
            direction="SELL",
            disclaimer=DISCLAIMER,
        )
        assert message == f"{PROXIMITY_SAMPLE_BODY}\n\n{DISCLAIMER}"

    def test_triggered_message_ends_with_disclaimer(self):
        message = templates.build_triggered_message(
            main_title="", target_price=Decimal("3710.25"), direction="SELL", disclaimer=DISCLAIMER
        )
        assert message == f"{TRIGGERED_SAMPLE_BODY}\n\n{DISCLAIMER}"

    def test_default_disclaimer_used_when_empty(self):
        message = templates.build_triggered_message(
            main_title="", target_price=Decimal("3710.25"), direction="SELL", disclaimer=""
        )
        assert message.endswith(templates.DISCLAIMER_DEFAULT)

    def test_builder_adapts_alert_objects(self):
        builder = templates.TemplateMessageBuilder()
        alert = SimpleNamespace(
            target_price=Decimal("3581.40"),
            direction="SELL",
            main_title="سیگنال طلا",
            sub_title="",
        )
        proximity = builder.proximity(
            alert=alert, price=Decimal("3581.20"), distance_pips=Decimal("2.0"), disclaimer=DISCLAIMER
        )
        assert proximity.startswith(PROXIMITY_SAMPLE_BODY)
        assert proximity.endswith(DISCLAIMER)
        triggered = builder.triggered(alert=alert, disclaimer=DISCLAIMER)
        assert triggered.startswith("سیگنال طلا\nسیگنال معاملاتی فعال شد! 📉")
        assert triggered.endswith(DISCLAIMER)

    def test_start_and_help_include_disclaimer(self):
        assert DISCLAIMER in templates.format_start(DISCLAIMER)
        assert DISCLAIMER in templates.format_help(DISCLAIMER)
        assert DISCLAIMER in templates.format_start("")
