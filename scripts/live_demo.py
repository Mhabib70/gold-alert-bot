"""Live end-to-end demo against the real Bale API.

Drives the real bot router (with the real Bale client) as the first admin chat:
/start, /help, price status, the 7-step add-alert wizard (creates live sample
alerts that the running service then evaluates and delivers), alerts list,
admin settings, live source test and event logs.

Run from the project root while the service is running:
    python scripts/live_demo.py
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.container import build_container  # noqa: E402
from app.infrastructure.bale.client import BaleClient  # noqa: E402


class SpyBale:
    """Wraps the real Bale client, printing everything the bot sends."""

    def __init__(self, inner: BaleClient) -> None:
        self._inner = inner
        self.sent: list[str] = []

    def send_message(self, chat_id: int, text: str, reply_markup=None, **kwargs):
        self.sent.append(text)
        print("\n>>> [sendMessage]", "-" * 50)
        print(text)
        print("-" * 68)
        return self._inner.send_message(chat_id, text, reply_markup=reply_markup, **kwargs)

    def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup=None, **kwargs):
        self.sent.append(text)
        print("\n>>> [editMessageText]", "-" * 48)
        print(text)
        print("-" * 68)
        return self._inner.edit_message_text(
            chat_id, message_id, text, reply_markup=reply_markup, **kwargs
        )

    def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> bool:
        return True  # synthetic callback id; nothing to answer on Bale side

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


def main() -> int:
    os.chdir(ROOT)
    env = Settings()
    admin_id = env.admin_ids[0]
    db_path = env.database_url.replace("sqlite:///", "")
    if db_path.startswith("./"):
        db_path = str(ROOT / db_path[2:])

    real = BaleClient(env.bale_bot_token, env.bale_api_base_url)
    me = real.get_me()
    print(f"Bot: @{me.get('username')} ({me.get('first_name')}) | admin chat: {admin_id}")

    spy = SpyBale(real)
    c = build_container(env, bale=spy)

    update_id = [900000]

    def send_text(text: str) -> None:
        update_id[0] += 1
        c.router.handle_update(
            {
                "update_id": update_id[0],
                "message": {
                    "message_id": update_id[0],
                    "from": {"id": admin_id},
                    "chat": {"id": admin_id, "type": "private"},
                    "text": text,
                },
            }
        )
        time.sleep(0.4)

    def click(data: str) -> None:
        update_id[0] += 1
        c.router.handle_update(
            {
                "update_id": update_id[0],
                "callback_query": {
                    "id": f"demo-{update_id[0]}",
                    "from": {"id": admin_id},
                    "data": data,
                },
            }
        )
        time.sleep(0.4)

    def outbox_rows():
        con = sqlite3.connect(db_path)
        try:
            return list(
                con.execute(
                    "select id, kind, status, attempts, alert_id, created_at, sent_at from outbox "
                    "where kind in ('proximity','triggered') order by id"
                )
            )
        finally:
            con.close()

    def alert_rows():
        con = sqlite3.connect(db_path)
        try:
            return list(
                con.execute(
                    "select id, direction, target_price, proximity_pips, status, enabled, "
                    "proximity_sent_at, triggered_at from alerts order by id"
                )
            )
        finally:
            con.close()

    # 1) Fetch one live price in this process so status / immediate evaluation work.
    print("\n=== 1) Live price fetch ===")
    result = c.prices.fetch_and_store(force=True)
    if not result.ok or result.price is None:
        print("FAILED to fetch live price:", result.reason, result.source_statuses)
        return 1
    price: Decimal = result.price
    print(f"price={price} source={result.quote.source if result.quote else '-'}")

    # 2) Basic commands.
    print("\n=== 2) /start ===")
    send_text("/start")
    print("\n=== 3) /help ===")
    send_text("/help")
    print("\n=== 4) status (keyword) ===")
    send_text("وضعیت قیمت")
    print("\n=== 5) /id ===")
    send_text("/id")

    # 3) Sample alerts via the real 7-step wizard: one SELL and one BUY, each
    #    one pip (0.10) away from the live price so proximity fires immediately
    #    and the main alert triggers as soon as price moves one pip.
    def create_alert(direction: str, target: Decimal, label: str) -> None:
        print(f"\n=== Wizard: {label} ({direction} @ {target}) ===")
        send_text("/add_alert")
        send_text(str(target))
        click(f"wiz:dir:{direction}")
        click("wiz:mt:0")
        click("wiz:st:0")
        click("wiz:pips:10")
        click("wiz:en:1")
        click("wiz:confirm")

    step = Decimal("0.10")
    sell_target = (price + step).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    buy_target = (price - step).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    create_alert("SELL", sell_target, "sample SELL")
    create_alert("BUY", buy_target, "sample BUY")

    print("\n=== Alerts in DB right after creation ===")
    for row in alert_rows():
        print(row)
    print("=== Outbox (proximity/triggered) right after creation ===")
    for row in outbox_rows():
        print(row)

    # 4) Alerts list and settings views.
    print("\n=== 6) Alerts list ===")
    click("menu:alerts")
    print("\n=== 7) Admin settings menu ===")
    click("menu:settings")
    print("\n=== 8) Live source test ===")
    click("src:test")
    print("\n=== 9) Recent event logs ===")
    click("logs:show")

    # 5) Wait for the running service to evaluate the alerts and deliver the
    #    proximity / triggered messages through the outbox worker.
    print("\n=== 10) Waiting for the running service to deliver alerts (max 150s) ===")
    deadline = time.time() + 150
    triggered_seen = 0
    while time.time() < deadline:
        rows = outbox_rows()
        sent = [r for r in rows if r[2] == "sent"]
        triggered_seen = sum(1 for r in sent if r[1] == "triggered")
        if triggered_seen >= 1 and all(r[2] in ("sent", "failed") for r in rows):
            break
        time.sleep(3)

    print("\n=== Final alerts ===")
    for row in alert_rows():
        print(row)
    print("\n=== Final outbox (proximity/triggered) ===")
    for row in outbox_rows():
        print(row)
    print("\n=== Done ===")
    return 0 if triggered_seen >= 1 else 2


if __name__ == "__main__":
    raise SystemExit(main())
