"""Security and lifecycle tests for the web panel (session, CSRF, rate limit, live toggle)."""

from __future__ import annotations

import hashlib
import hmac
import re
import time

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.domain.enums import OutboxStatus
from app.infrastructure.db.models import OutboxMessage
from app.interfaces.web.panel import create_app
from tests.conftest import FakeClock, FakeSource, build_test_container


def setup(tmp_path, **env):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3570.00", clock)
    base = {"web_panel_enabled": True, "web_admin_token": "secret-token"}
    base.update(env)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock, env_overrides=base)
    c.prices.fetch_and_store(force=True)
    return c, clock, source


def csrf_from(html_text: str) -> str:
    match = re.search(r"name='csrf' value='([^']+)'", html_text)
    assert match, "csrf field not found"
    return match.group(1)


def login(client: TestClient) -> str:
    page = client.get("/login", follow_redirects=False)
    assert page.status_code == 200
    csrf = csrf_from(page.text)
    response = client.post(
        "/login", data={"csrf": csrf, "token": "secret-token"}, follow_redirects=False
    )
    assert response.status_code == 303
    return csrf


class TestPanelLifecycle:
    def test_panel_toggle_takes_effect_without_restart(self, tmp_path):
        c, _clock, _source = setup(tmp_path, web_panel_enabled=False)
        client = TestClient(create_app(c, webhook_enabled=False))
        assert client.get("/login").status_code == 404
        assert client.get("/health").json()["panel"] is False

        c.settings.set("web_panel_enabled", "1", actor=999)
        assert client.get("/login").status_code == 200
        assert client.get("/health").json()["panel"] is True

        c.settings.set("web_panel_enabled", "0", actor=999)
        assert client.get("/login").status_code == 404

    def test_health_reports_price_and_outbox(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        c.alerts.create_alert(
            owner_chat_id=111, target_price="3570.10", direction="SELL", proximity_pips="2"
        )
        client = TestClient(create_app(c, webhook_enabled=False))
        payload = client.get("/health").json()
        assert payload["status"] == "ok"
        assert payload["price"] == "3570.00"
        assert payload["source"] == "twelvedata"
        assert payload["outbox"].get("queued", 0) >= 1


class TestPanelSecurity:
    def test_session_cookie_flags(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        client = TestClient(create_app(c, webhook_enabled=False))
        page = client.get("/login")
        csrf = csrf_from(page.text)
        response = client.post(
            "/login", data={"csrf": csrf, "token": "secret-token"}, follow_redirects=False
        )
        cookie_header = response.headers.get("set-cookie", "").lower()
        assert "panel_session=" in cookie_header
        assert "httponly" in cookie_header
        assert "samesite=lax" in cookie_header

    def test_expired_session_is_rejected(self, tmp_path):
        c, _clock, _source = setup(tmp_path, web_session_ttl_sec=60)
        client = TestClient(create_app(c, webhook_enabled=False))
        nonce = "abc123"
        issued = int(time.time()) - 3600
        sig = hmac.new(
            b"secret-token", f"session:{nonce}:{issued}".encode(), hashlib.sha256
        ).hexdigest()
        client.cookies.set("panel_session", f"{nonce}.{issued}.{sig}")
        response = client.get("/", follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/login"

    def test_csrf_is_bound_to_the_session(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        client_a = TestClient(create_app(c, webhook_enabled=False))
        csrf_a = login(client_a)

        client_b = TestClient(create_app(c, webhook_enabled=False))
        csrf_b = csrf_from(client_b.get("/login").text)
        assert csrf_a != csrf_b
        # client B posts with client A's token -> rejected
        response = client_b.post(
            "/login", data={"csrf": csrf_a, "token": "secret-token"}, follow_redirects=False
        )
        assert response.status_code == 200 and "CSRF" in response.text

    def test_login_rate_limit_blocks_after_failures(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        client = TestClient(create_app(c, webhook_enabled=False))
        csrf = csrf_from(client.get("/login").text)
        for _ in range(5):
            bad = client.post("/login", data={"csrf": csrf, "token": "wrong"})
            assert bad.status_code == 200
        blocked = client.post("/login", data={"csrf": csrf, "token": "secret-token"})
        assert blocked.status_code == 429

    def test_panel_retry_failed_outbox_endpoint(self, tmp_path):
        c, _clock, _source = setup(tmp_path, outbox_max_attempts=1)
        c.alerts.create_alert(
            owner_chat_id=111, target_price="3570.10", direction="SELL", proximity_pips="2"
        )
        c.bale.fail_send = True
        c.notifier.process_outbox()
        c.bale.fail_send = False
        client = TestClient(create_app(c, webhook_enabled=False))
        csrf = login(client)
        response = client.post("/outbox/retry", data={"csrf": csrf}, follow_redirects=False)
        assert response.status_code == 303
        with c.session_factory() as session:
            rows = list(session.scalars(select(OutboxMessage)))
        proximity = [r for r in rows if r.kind == "proximity"][0]
        assert proximity.status == OutboxStatus.QUEUED.value
