"""Tests for the optional FastAPI web panel and the webhook endpoint."""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from app.interfaces.web.panel import create_app
from tests.conftest import FakeClock, FakeSource, build_test_container, run_wizard


def setup(tmp_path, **env):
    clock = FakeClock()
    source = FakeSource("twelvedata", "3570.00", clock)
    c = build_test_container(tmp_path, sources={"twelvedata": source}, clock=clock, env_overrides=env)
    c.prices.fetch_and_store(force=True)
    return c, clock, source


def csrf_from(html_text: str) -> str:
    match = re.search(r"name='csrf' value='([^']+)'", html_text)
    assert match, "csrf field not found in login page"
    return match.group(1)


class TestWebhook:
    def test_webhook_processes_update(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        client = TestClient(create_app(c, webhook_enabled=True))
        assert client.get("/health").json()["status"] == "ok"
        response = client.post(
            "/webhook",
            json={
                "update_id": 1,
                "message": {
                    "message_id": 1,
                    "from": {"id": 111},
                    "chat": {"id": 111},
                    "text": "/start",
                },
            },
        )
        assert response.status_code == 200
        assert response.json() == {"ok": True}
        assert any("سلام" in text for text in c.bale.messages_to(111))

    def test_webhook_secret_is_verified(self, tmp_path):
        c, _clock, _source = setup(tmp_path, bale_webhook_secret="s3cret")
        client = TestClient(create_app(c, webhook_enabled=True))
        update = {"update_id": 1, "message": {"message_id": 1, "from": {"id": 111}, "chat": {"id": 111}, "text": "/start"}}
        assert client.post("/webhook", json=update).status_code == 403
        ok = client.post("/webhook", json=update, headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"})
        assert ok.status_code == 200
        # the secret can also be supplied in the path
        assert client.post("/webhook/s3cret", json=update).status_code == 200

    def test_panel_disabled_means_no_panel_routes(self, tmp_path):
        c, _clock, _source = setup(tmp_path)
        client = TestClient(create_app(c, webhook_enabled=False))
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 404
        assert client.get("/login").status_code == 404


class TestPanel:
    def _login(self, client: TestClient) -> str:
        page = client.get("/login", follow_redirects=False)
        assert page.status_code == 200
        csrf = csrf_from(page.text)
        response = client.post(
            "/login", data={"csrf": csrf, "token": "secret-token"}, follow_redirects=False
        )
        assert response.status_code == 303
        assert "panel_session" in response.cookies or "panel_session" in client.cookies
        return csrf

    def test_dashboard_requires_authentication(self, tmp_path):
        c, _clock, _source = setup(tmp_path, web_panel_enabled=True, web_admin_token="secret-token")
        client = TestClient(create_app(c, webhook_enabled=False))
        response = client.get("/", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/login"
        response = client.get("/logs", follow_redirects=False)
        assert response.status_code == 303

    def test_login_rejects_wrong_token_and_bad_csrf(self, tmp_path):
        c, _clock, _source = setup(tmp_path, web_panel_enabled=True, web_admin_token="secret-token")
        client = TestClient(create_app(c, webhook_enabled=False))
        csrf = csrf_from(client.get("/login").text)
        bad = client.post("/login", data={"csrf": csrf, "token": "wrong"}, follow_redirects=False)
        assert bad.status_code == 200 and "نامعتبر" in bad.text
        bad_csrf = client.post("/login", data={"csrf": "nope", "token": "secret-token"}, follow_redirects=False)
        assert bad_csrf.status_code == 200 and "نامعتبر" in bad_csrf.text

    def test_dashboard_toggle_settings_logs_and_delete(self, tmp_path):
        c, _clock, _source = setup(tmp_path, web_panel_enabled=True, web_admin_token="secret-token")
        run_wizard(c, 111, target="3581.40", direction="SELL", pips="2")
        alert = c.alerts.list_alerts(111).items[0]
        client = TestClient(create_app(c, webhook_enabled=False))
        csrf = self._login(client)

        dashboard = client.get("/")
        assert dashboard.status_code == 200
        assert "وضعیت قیمت XAUUSD" in dashboard.text
        assert "3570.00" in dashboard.text
        assert f"#{alert.id}" in dashboard.text

        toggled = client.post(f"/alerts/{alert.id}/toggle", data={"csrf": csrf}, follow_redirects=False)
        assert toggled.status_code == 303
        assert c.alerts.get_alert(alert.id).enabled is False

        saved = client.post(
            "/settings",
            data={
                "csrf": csrf,
                "price_poll_interval_sec": "25",
                "price_field": "last",
                "default_proximity_pips": "7",
            },
            follow_redirects=False,
        )
        assert saved.status_code == 303
        assert c.settings.get("price_poll_interval_sec") == 25
        assert c.settings.get("price_field") == "last"
        assert str(c.settings.get("default_proximity_pips")) == "7"

        invalid = client.post(
            "/settings", data={"csrf": csrf, "price_poll_interval_sec": "1"}, follow_redirects=False
        )
        assert "err=" in invalid.headers["location"]
        assert c.settings.get("price_poll_interval_sec") == 25

        logs = client.get("/logs")
        assert logs.status_code == 200
        assert "آخرین رویدادها" in logs.text

        deleted = client.post(f"/alerts/{alert.id}/delete", data={"csrf": csrf}, follow_redirects=False)
        assert deleted.status_code == 303
        assert c.alerts.get_alert(alert.id) is None

    def test_csrf_is_enforced_on_posts(self, tmp_path):
        c, _clock, _source = setup(tmp_path, web_panel_enabled=True, web_admin_token="secret-token")
        run_wizard(c, 111, target="3581.40", direction="SELL", pips="2")
        alert = c.alerts.list_alerts(111).items[0]
        client = TestClient(create_app(c, webhook_enabled=False))
        self._login(client)

        response = client.post(f"/alerts/{alert.id}/delete", data={"csrf": "wrong"})
        assert "CSRF" in response.text
        assert c.alerts.get_alert(alert.id) is not None

        response = client.post(
            "/settings", data={"csrf": "wrong", "price_poll_interval_sec": "99"}
        )
        assert "CSRF" in response.text
        assert c.settings.get("price_poll_interval_sec") == 15

    def test_logout_clears_session(self, tmp_path):
        c, _clock, _source = setup(tmp_path, web_panel_enabled=True, web_admin_token="secret-token")
        client = TestClient(create_app(c, webhook_enabled=False))
        csrf = self._login(client)
        response = client.post("/logout", data={"csrf": csrf}, follow_redirects=False)
        assert response.status_code == 303
        again = client.get("/", follow_redirects=False)
        assert again.status_code == 303
