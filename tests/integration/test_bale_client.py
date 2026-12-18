"""Bale API client tests using a fake HTTP transport (no network access)."""

from __future__ import annotations

import pytest

from app.infrastructure.bale.client import BaleApiError, BaleClient


class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload


class FakeHttp:
    def __init__(self, payload: dict | None = None) -> None:
        self.payload = payload or {"ok": True, "result": []}
        self.calls: list[dict] = []

    def post(self, url: str, *, json: dict, timeout: float):
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        return FakeResponse(self.payload)


def test_get_updates_sends_timeout_in_body_and_longer_http_timeout():
    http = FakeHttp({"ok": True, "result": [{"update_id": 1}]})
    client = BaleClient("123:secret", http_client=http)

    updates = client.get_updates(offset=5, timeout=25, allowed_updates=["message"])

    assert updates == [{"update_id": 1}]
    call = http.calls[0]
    assert call["url"].endswith("/getUpdates")
    assert call["json"] == {"timeout": 25, "offset": 5, "allowed_updates": ["message"]}
    assert call["timeout"] == 35


def test_send_message_posts_html_payload():
    http = FakeHttp({"ok": True, "result": {"message_id": 9}})
    client = BaleClient("123:secret", http_client=http)

    result = client.send_message(42, "<b>hi</b>", reply_markup={"inline_keyboard": []})

    assert result == {"message_id": 9}
    body = http.calls[0]["json"]
    assert body["chat_id"] == 42
    assert body["parse_mode"] == "HTML"
    assert body["text"] == "<b>hi</b>"
    assert "reply_to_message_id" not in body


def test_api_error_raises_with_description():
    http = FakeHttp({"ok": False, "description": "Bad Request", "error_code": 400})
    client = BaleClient("123:secret", http_client=http)

    with pytest.raises(BaleApiError) as excinfo:
        client.send_message(1, "x")

    assert excinfo.value.error_code == 400
    assert "Bad Request" in str(excinfo.value)
    assert "123:secret" not in str(excinfo.value)
