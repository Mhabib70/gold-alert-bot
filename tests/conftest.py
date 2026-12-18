"""Shared pytest fixtures and test doubles (no network, no real tokens)."""

from __future__ import annotations

import sys
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.container import build_container  # noqa: E402
from app.domain.models import PriceQuote  # noqa: E402
from app.infrastructure.bale.client import BaleApiError  # noqa: E402
from app.infrastructure.db.base import Base  # noqa: E402
from app.infrastructure.price_sources.base import PriceSourceError  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"

DISCLAIMER = (
    "این ربات صرفاً ابزار اطلاع‌رسانی است و مشاورهٔ مالی محسوب نمی‌شود. "
    "مسئولیت تصمیم‌های معاملاتی با خود شماست."
)

PROXIMITY_SAMPLE_BODY = (
    "⚠️ هشدار نزدیک شدن به سیگنال ⚠️\n"
    "\n"
    "قیمت فعلی : 3581.20\n"
    "سطح هشدار اصلی : 3581.40\n"
    "فاصله تا سطح اصلی : 2 پیپ\n"
    "اقدام احتمالی : فروش (SELL) 🔴\n"
    "منتظر رسیدن قیمت به سطح اصلی باشید. ⏳"
)

TRIGGERED_SAMPLE_BODY = (
    "سیگنال معاملاتی فعال شد! 📉\n"
    "قیمت اونس به سطح هشدار 3710.25 رسید. ⚠️\n"
    "اقدام معاملاتی : فروش (SELL) 🔴"
)


class FakeClock:
    """Deterministic UTC clock."""

    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2026, 12, 17, 10, 0, 0, tzinfo=timezone.utc)
        self.mono = 1000.0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> datetime:
        self.now = self.now + timedelta(seconds=seconds)
        self.mono += seconds
        return self.now

    def monotonic(self) -> float:
        return self.mono


class FakeSource:
    """Price source test double with a mutable price / error."""

    def __init__(
        self,
        name: str = "twelvedata",
        price: str | Decimal | None = "3581.20",
        clock: FakeClock | None = None,
        *,
        error: Exception | None = None,
        stale_seconds: int = 0,
        bid_ask: bool = True,
        timestamp: datetime | None = None,
    ) -> None:
        self.name = name
        self.price = Decimal(str(price)) if price is not None else None
        self.clock = clock or FakeClock()
        self.error = error
        self.stale_seconds = stale_seconds
        self.bid_ask = bid_ask
        self.timestamp = timestamp
        self.calls = 0

    def set_price(self, price: str | Decimal) -> None:
        self.price = Decimal(str(price))

    def fail(self, error: Exception | None = None) -> None:
        self.error = error or PriceSourceError(f"{self.name}: simulated failure")

    def fetch_quote(self, symbol: str = "XAUUSD") -> PriceQuote:
        self.calls += 1
        if self.error is not None:
            raise self.error
        if self.price is None:
            raise PriceSourceError(f"{self.name}: no price")
        ts = self.timestamp if self.timestamp is not None else self.clock() - timedelta(seconds=self.stale_seconds)
        if self.bid_ask:
            return PriceQuote.from_values(
                source=self.name,
                symbol=symbol,
                timestamp=ts,
                bid=self.price - Decimal("0.1"),
                ask=self.price + Decimal("0.1"),
                last=self.price,
            )
        return PriceQuote.from_values(source=self.name, symbol=symbol, timestamp=ts, last=self.price)


class FakeBaleClient:
    """Records every outgoing API call; can simulate delivery failures."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.answers: list[dict] = []
        self.deleted: list[tuple[int, int]] = []
        self.fail_send = False
        self.fail_error = "simulated send failure"
        self._next_id = 1000

    def send_message(self, chat_id, text, *, reply_markup=None, parse_mode="HTML", reply_to_message_id=None):
        if self.fail_send:
            raise BaleApiError("sendMessage", self.fail_error)
        self._next_id += 1
        record = {
            "message_id": self._next_id,
            "chat_id": chat_id,
            "text": text,
            "reply_markup": reply_markup,
            "parse_mode": parse_mode,
        }
        self.sent.append(record)
        return {"message_id": record["message_id"]}

    def edit_message_text(self, chat_id, message_id, text, *, reply_markup=None, parse_mode="HTML"):
        self.edits.append(
            {"chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": reply_markup}
        )
        return True

    def answer_callback_query(self, callback_query_id, text=None):
        self.answers.append({"id": callback_query_id, "text": text})
        return True

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True

    def get_updates(self, offset=None, timeout=25, allowed_updates=None):
        return []

    def set_webhook(self, url, secret_token=None):
        return True

    # helpers ---------------------------------------------------------------
    def messages_to(self, chat_id: int) -> list[str]:
        return [m["text"] for m in self.sent if m["chat_id"] == chat_id]

    def proximity_messages(self, chat_id: int | None = None) -> list[str]:
        return [
            m["text"]
            for m in self.sent
            if "⚠️ هشدار نزدیک شدن به سیگنال ⚠️" in m["text"]
            and (chat_id is None or m["chat_id"] == chat_id)
        ]

    def triggered_messages(self, chat_id: int | None = None) -> list[str]:
        return [
            m["text"]
            for m in self.sent
            if "سیگنال معاملاتی فعال شد!" in m["text"]
            and (chat_id is None or m["chat_id"] == chat_id)
        ]

    def alert_messages(self, chat_id: int | None = None) -> list[str]:
        return self.proximity_messages(chat_id) + self.triggered_messages(chat_id)

    def last_text(self, chat_id: int | None = None) -> str:
        if chat_id is None:
            return self.edits[-1]["text"] if self.edits else (self.sent[-1]["text"] if self.sent else "")
        items = [m for m in self.sent if m["chat_id"] == chat_id]
        return items[-1]["text"] if items else ""


def make_env(tmp_path, **overrides) -> Settings:
    defaults = dict(
        _env_file=None,
        bale_bot_token="test-token",
        admin_chat_ids="999",
        database_url=f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        price_poll_interval_sec=15,
        free_plan_mode=False,
        default_proximity_pips=Decimal("10"),
        pip_size_xauusd=Decimal("0.10"),
        price_source_priority="twelvedata,okx_xaut,bybit_xaut,goldapi_free,alphavantage,metalpriceapi,goldapi,yahoo",
        price_field="mid",
        price_stale_after_sec=60,
        timezone="Asia/Tehran",
        twelvedata_api_key="k1",
        alphavantage_api_key="k2",
        metalpriceapi_key="k3",
        goldapi_key="k4",
        outbox_base_backoff_sec=5,
        outbox_max_attempts=3,
        admin_alert_cooldown_sec=900,
        log_level="WARNING",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def build_test_container(tmp_path, *, sources: dict, bale=None, clock=None, env_overrides=None, create_tables=True):
    env = make_env(tmp_path, **(env_overrides or {}))
    clock = clock or FakeClock()
    bale = bale or FakeBaleClient()
    container = build_container(
        env, bale=bale, sources=sources, clock=clock, monotonic=clock.monotonic, sleeper=lambda _s: None
    )
    if create_tables:
        Base.metadata.create_all(container.engine)
    return container


def send_text(container, chat_id: int, text: str, user_id: int | None = None) -> None:
    container.router.handle_update(
        {
            "update_id": 1,
            "message": {
                "message_id": 100,
                "from": {"id": user_id or chat_id},
                "chat": {"id": chat_id, "type": "private"},
                "text": text,
            },
        }
    )


def click(container, chat_id: int, data: str, message_id: int = 200, user_id: int | None = None) -> None:
    container.router.handle_update(
        {
            "update_id": 2,
            "callback_query": {
                "id": str(uuid.uuid4()),
                "from": {"id": user_id or chat_id},
                "message": {"message_id": message_id, "chat": {"id": chat_id, "type": "private"}},
                "data": data,
            },
        }
    )


def run_wizard(
    container,
    chat_id: int,
    *,
    target: str,
    direction: str = "SELL",
    main_title: str = "none",
    sub_title: str = "none",
    pips: str = "2",
    enabled: str = "1",
    confirm: bool = True,
    user_id: int | None = None,
) -> None:
    send_text(container, chat_id, "/add_alert", user_id=user_id)
    send_text(container, chat_id, target, user_id=user_id)
    click(container, chat_id, f"wiz:dir:{direction}", user_id=user_id)
    click(container, chat_id, f"wiz:mt:{main_title}", user_id=user_id)
    click(container, chat_id, f"wiz:st:{sub_title}", user_id=user_id)
    click(container, chat_id, f"wiz:pips:{pips}", user_id=user_id)
    click(container, chat_id, f"wiz:en:{enabled}", user_id=user_id)
    if confirm:
        click(container, chat_id, "wiz:confirm", user_id=user_id)


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()
