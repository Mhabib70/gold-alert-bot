"""Minimal Bale Bot API client.

Bale exposes a Telegram-compatible Bot API at ``https://tapi.bale.ai/bot<token>/<method>``.
Method names used here (`getMe`, `getUpdates`, `sendMessage`, `editMessageText`,
`answerCallbackQuery`, `deleteMessage`, `setWebhook`) follow the Telegram Bot API
conventions.  Differences / notes for Bale:

* The base URL is `https://tapi.bale.ai` (NOT api.telegram.org).
* `parse_mode` supports "HTML" and "Markdown"; "MarkdownV2" is not used here.
* Error payloads follow the same ``{"ok": false, "description": ..., "error_code": ...}``
  shape as Telegram.
* The token is part of the URL path, so the URL is never logged or included in
  exception messages.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


class BaleApiError(RuntimeError):
    """Raised when the Bale API answers with ``ok=false`` or a transport error."""

    def __init__(self, method: str, description: str, error_code: int | None = None) -> None:
        super().__init__(f"Bale API error in {method}: {description}")
        self.method = method
        self.description = description
        self.error_code = error_code

    @property
    def is_not_modified(self) -> bool:
        return "not modified" in self.description.lower()


class BaleClient:
    """Thin synchronous client around the Bale Bot API."""

    def __init__(
        self,
        token: str,
        base_url: str = "https://tapi.bale.ai",
        timeout: float = 15.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not token:
            raise ValueError("Bale bot token is required")
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._http = http_client or httpx.Client()

    def _url(self, method: str) -> str:
        return f"{self._base_url}/bot{self._token}/{method}"

    def call(
        self, method: str, *, http_timeout: float | None = None, **params: Any
    ) -> Any:
        """Call an API method and return its `result` (raises BaleApiError on failure).

        ``http_timeout`` controls the HTTP transport timeout only; all other keyword
        arguments (including a method parameter named ``timeout``) are sent in the
        JSON body.
        """
        body = {key: value for key, value in params.items() if value is not None}
        try:
            response = self._http.post(
                self._url(method), json=body, timeout=http_timeout or self._timeout
            )
        except httpx.HTTPError as exc:
            raise BaleApiError(method, f"transport error: {type(exc).__name__}") from exc

        try:
            data = response.json()
        except ValueError as exc:
            raise BaleApiError(method, f"invalid JSON response (HTTP {response.status_code})") from exc

        if not isinstance(data, dict) or not data.get("ok"):
            description = str(data.get("description", "unknown error")) if isinstance(data, dict) else "unknown error"
            error_code = data.get("error_code") if isinstance(data, dict) else response.status_code
            raise BaleApiError(method, description, error_code)
        return data.get("result")

    # ------------------------------------------------------------------ methods
    def get_me(self) -> dict:
        return self.call("getMe")

    def get_updates(
        self,
        offset: int | None = None,
        timeout: int = 25,
        allowed_updates: list[str] | None = None,
    ) -> list[dict]:
        params: dict[str, Any] = {"timeout": timeout}
        if offset is not None:
            params["offset"] = offset
        if allowed_updates:
            params["allowed_updates"] = allowed_updates
        result = self.call("getUpdates", http_timeout=timeout + 10, **params)
        return list(result or [])

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict | None = None,
        parse_mode: str | None = "HTML",
        reply_to_message_id: int | None = None,
    ) -> dict:
        return self.call(
            "sendMessage",
            chat_id=chat_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
            reply_to_message_id=reply_to_message_id,
        )

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict | None = None,
        parse_mode: str | None = "HTML",
    ) -> dict | bool:
        return self.call(
            "editMessageText",
            chat_id=chat_id,
            message_id=message_id,
            text=text,
            reply_markup=reply_markup,
            parse_mode=parse_mode,
        )

    def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> bool:
        return bool(self.call("answerCallbackQuery", callback_query_id=callback_query_id, text=text))

    def delete_message(self, chat_id: int, message_id: int) -> bool:
        return bool(self.call("deleteMessage", chat_id=chat_id, message_id=message_id))

    def set_webhook(self, url: str, secret_token: str | None = None) -> bool:
        return bool(self.call("setWebhook", url=url, secret_token=secret_token))
