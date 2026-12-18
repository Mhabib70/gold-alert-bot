"""Bale bot router: turns raw updates into service calls and rendered responses.

Handlers contain no business rules; they validate input, delegate to application
services and render the result. All texts are HTML-escaped before sending.
"""

from __future__ import annotations

import html
import json
import logging
from datetime import datetime
from decimal import Decimal

from sqlalchemy.orm import Session, sessionmaker

from app.application.admin_service import AdminService
from app.application.alert_service import AlertService
from app.application.errors import UserError, ValidationError
from app.application.events import EventLogger
from app.application.rate_limit import DuplicateGuard, SlidingWindowRateLimiter
from app.application.settings_service import (
    FREE_PLAN_MIN_POLL_INTERVAL_SEC,
    TWELVEDATA_FREE_DAILY_LIMIT,
    SettingsService,
)
from app.application.validation import (
    normalize_digits,
    parse_chat_id,
    parse_direction,
    parse_price,
    parse_proximity_pips,
    validate_title,
)
from app.config import Settings
from app.domain.enums import EventType
from app.domain.pricing import format_distance, format_price
from app.domain.timeutils import ensure_utc, utcnow
from app.infrastructure.bale.client import BaleApiError, BaleClient
from app.infrastructure.db import repositories as repo
from app.interfaces.bot import keyboards, templates

logger = logging.getLogger(__name__)

WIZARD_STEPS = (
    "target_price",
    "direction",
    "main_title",
    "main_title_input",
    "sub_title",
    "sub_title_input",
    "proximity_pips",
    "proximity_custom",
    "enabled",
    "confirm",
)

_TRUE_WORDS = {"فعال", "بله", "1", "true", "✅", "روشن", "on", "yes"}
_FALSE_WORDS = {"غیرفعال", "خیر", "0", "false", "⏸", "خاموش", "off", "no"}

_COMMANDS = {
    "/start": "start",
    "/help": "help",
    "/add_alert": "add",
    "/alerts": "alerts",
    "/status": "status",
    "/settings": "settings",
    "/cancel": "cancel",
    "/id": "id",
}
_KEYWORDS = {
    "شروع": "start",
    "راهنما": "help",
    "افزودن هشدار": "add",
    "لیست هشدارها": "alerts",
    "وضعیت قیمت": "status",
    "تنظیمات": "settings",
    "لغو": "cancel",
}
_FIELD_HINTS = {
    "target_price": "مثلاً 3581.40",
    "main_title": "حداکثر ۱۰۰ کاراکتر — برای حذف عنوان «بدون عنوان» بفرستید",
    "sub_title": "حداکثر ۱۰۰ کاراکتر — برای حذف عنوان «بدون عنوان» بفرستید",
    "proximity_pips": "عدد مثبت بر حسب پیپ، مثلاً 10",
    "direction": "خرید (BUY) یا فروش (SELL)",
    "enabled": "فعال یا غیرفعال",
}


class BotRouter:
    def __init__(
        self,
        *,
        bale: BaleClient,
        alert_service: AlertService,
        price_service,
        settings_service: SettingsService,
        admin_service: AdminService,
        events: EventLogger,
        session_factory: sessionmaker[Session],
        env: Settings,
        conversation_timeout_sec: int = 600,
        clock=utcnow,
        monotonic=None,
        notifier=None,
    ) -> None:
        import time as _time

        self._bale = bale
        self._alerts = alert_service
        self._prices = price_service
        self._settings = settings_service
        self._admins = admin_service
        self._events = events
        self._session_factory = session_factory
        self._env = env
        self._timeout = conversation_timeout_sec
        self._clock = clock
        self._mono = monotonic or _time.monotonic
        self._notifier = notifier
        self._panel_sync = None
        self._rate = SlidingWindowRateLimiter(clock=self._mono)
        self._dupes = DuplicateGuard(clock=self._mono)
        self._last_rate_warn: dict[int, float] = {}

    def set_panel_sync(self, callback) -> None:
        """Register a callback used to start/stop the web panel when its setting changes."""
        self._panel_sync = callback

    def _sync_panel(self) -> None:
        if self._panel_sync is None:
            return
        try:
            self._panel_sync()
        except Exception:  # noqa: BLE001 - panel failure must not break bot replies
            logger.exception("panel sync failed")

    # ================================================================== entry point
    def handle_update(self, update: dict) -> None:
        """Handle one raw Bale update (message or callback_query)."""
        if not isinstance(update, dict):
            return
        message = update.get("message")
        callback = update.get("callback_query")
        try:
            if message:
                self._handle_message(message)
            elif callback:
                self._handle_callback(callback)
        except Exception:  # noqa: BLE001 - never let one bad update kill polling
            logger.exception("Unhandled error while processing update")

    # ================================================================== transport helpers
    def _send(self, chat_id: int, text: str, markup: dict | None = None) -> None:
        try:
            self._bale.send_message(chat_id, text, reply_markup=markup)
        except BaleApiError as exc:
            logger.warning("sendMessage failed for chat %s: %s", chat_id, exc)

    def _render(self, chat_id: int, message_id: int | None, text: str, markup: dict | None = None) -> None:
        """Edit the callback message when possible, otherwise send a new one."""
        if message_id:
            try:
                self._bale.edit_message_text(chat_id, message_id, text, reply_markup=markup)
                return
            except BaleApiError as exc:
                if exc.is_not_modified:
                    return
                logger.info("editMessageText failed (%s); sending a new message", exc)
        self._send(chat_id, text, markup)

    def _answer(self, callback_id: str, text: str | None = None) -> None:
        if not callback_id:
            return
        try:
            self._bale.answer_callback_query(callback_id, text)
        except BaleApiError as exc:
            logger.debug("answerCallbackQuery failed: %s", exc)

    # ================================================================== shortcuts
    def _tz(self) -> str:
        return str(self._settings.get("timezone"))

    def _disclaimer(self) -> str:
        return str(self._settings.get("disclaimer_text"))

    def _is_admin(self, chat_id: int | None, user_id: int | None = None) -> bool:
        return self._admins.is_admin(chat_id, user_id)

    def _menu(self, chat_id: int | None, user_id: int | None = None) -> dict:
        return keyboards.main_menu(self._is_admin(chat_id, user_id))

    # ================================================================== conversation state
    def _get_state(self, chat_id: int):
        with self._session_factory() as session:
            return repo.get_conversation(session, chat_id)

    def _save_state(self, chat_id: int, flow: str, step: str, data: dict) -> None:
        with self._session_factory() as session:
            repo.save_conversation(session, chat_id, flow, step, data, self._clock())
            session.commit()

    def _clear_state(self, chat_id: int) -> None:
        with self._session_factory() as session:
            repo.delete_conversation(session, chat_id)
            session.commit()

    def _state_expired(self, state) -> bool:
        age = (self._clock() - ensure_utc(state.updated_at)).total_seconds()
        return age > self._timeout

    def _warn_rate_limit(self, chat_id: int) -> None:
        now = self._mono()
        last = self._last_rate_warn.get(chat_id, 0.0)
        if now - last < 60:
            return
        self._last_rate_warn[chat_id] = now
        self._events.log(
            EventType.USER_RATE_LIMITED.value,
            "user rate limit exceeded",
            level="WARNING",
            actor=chat_id,
        )
        self._send(chat_id, "⏳ تعداد پیام‌های شما زیاد است. لطفاً کمی صبر کنید و دوباره تلاش کنید.")

    # ================================================================== messages
    @staticmethod
    def _match_command(text: str) -> str | None:
        stripped = text.strip()
        if stripped.startswith("/"):
            command = stripped.split()[0].split("@")[0].lower()
            return _COMMANDS.get(command)
        return _KEYWORDS.get(stripped)

    def _handle_message(self, message: dict) -> None:
        chat_id = (message.get("chat") or {}).get("id")
        user_id = (message.get("from") or {}).get("id")
        if chat_id is None:
            return
        text = (message.get("text") or "").strip()
        if not text:
            self._send(
                chat_id,
                "فقط پیام‌های متنی پشتیبانی می‌شوند. لطفاً از دکمه‌های منو استفاده کنید.",
                self._menu(chat_id, user_id),
            )
            return

        limit = int(self._settings.get("user_rate_limit_per_min"))
        if not self._rate.allow(chat_id, limit):
            self._warn_rate_limit(chat_id)
            return

        command = self._match_command(text)

        if command in ("cancel", "start"):
            self._clear_state(chat_id)
            if command == "cancel":
                self._send(chat_id, "❌ عملیات لغو شد.", self._menu(chat_id, user_id))
            else:
                self._send(chat_id, templates.format_start(self._disclaimer()), self._menu(chat_id, user_id))
            return
        if command == "help":
            self._send(chat_id, templates.format_help(self._disclaimer()), self._menu(chat_id, user_id))
            return
        if command == "id":
            self._send(
                chat_id,
                f"🆔 شناسهٔ چت (chat_id): <code>{chat_id}</code>\n"
                f"👤 شناسهٔ کاربر (user_id): <code>{user_id}</code>",
            )
            return

        state = self._get_state(chat_id)
        if state is not None:
            if self._state_expired(state):
                self._clear_state(chat_id)
                self._send(
                    chat_id,
                    "⏳ زمان این مرحله به پایان رسید. لطفاً دوباره از منو شروع کنید.",
                    self._menu(chat_id, user_id),
                )
                return
            self._handle_state_input(chat_id, user_id, text, state)
            return

        if command == "add":
            self._start_wizard(chat_id, None)
        elif command == "alerts":
            self._show_alerts(chat_id, None, page=0)
        elif command == "status":
            self._show_status(chat_id, None)
        elif command == "settings":
            if not self._is_admin(chat_id, user_id):
                self._send(chat_id, "⛔ این بخش فقط برای ادمین‌ها است.", self._menu(chat_id, user_id))
                return
            self._show_settings(chat_id, None)
        else:
            self._send(
                chat_id,
                "متوجه نشدم. لطفاً از دکمه‌های منو استفاده کنید یا /help را بفرستید.",
                self._menu(chat_id, user_id),
            )

    def _handle_state_input(self, chat_id: int, user_id: int | None, text: str, state) -> None:
        if state.flow == "add_alert":
            self._handle_wizard_text(chat_id, user_id, text, state)
        elif state.flow == "edit_alert":
            self._handle_edit_input(chat_id, user_id, text, state)
        elif state.flow == "settings_set":
            self._handle_settings_input(chat_id, text, state)
        elif state.flow == "admins_add":
            self._handle_admins_input(chat_id, text, state)
        else:
            self._clear_state(chat_id)

    # ================================================================== wizard (add alert)
    def _wizard_presets(self, kind: str) -> list[str]:
        if kind == "main":
            candidates = [str(self._settings.get("default_main_title")), "سیگنال طلا", "سطح کلیدی"]
        else:
            candidates = [str(self._settings.get("default_sub_title")), "هشدار قیمت طلا", "سطح مهم"]
        presets: list[str] = []
        for candidate in candidates:
            candidate = candidate.strip()
            if candidate and candidate not in presets:
                presets.append(candidate)
        return presets

    def _wizard_prompt(self, step: str, data: dict) -> tuple[str, dict]:
        min_price, max_price = self._env.price_min, self._env.price_max
        if step == "target_price":
            text = (
                "➕ افزودن هشدار جدید (مرحلهٔ ۱ از ۷)\n\n"
                "نماد: XAUUSD (ثابت)\n\n"
                "💰 قیمت هدف را وارد کنید (مثلاً 3581.40):\n"
                f"بازهٔ مجاز: {min_price} تا {max_price}"
            )
            return text, keyboards.cancel_only()
        if step == "direction":
            text = (
                "🧭 جهت هشدار را انتخاب کنید (مرحلهٔ ۲ از ۷):\n\n"
                "🟢 خرید (BUY): هشدار وقتی قیمت به سطح هدف یا پایین‌تر از آن برسد.\n"
                "🔴 فروش (SELL): هشدار وقتی قیمت به سطح هدف یا بالاتر از آن برسد."
            )
            return text, keyboards.direction_keyboard()
        if step == "main_title":
            text = (
                "📝 عنوان هشدار اصلی را انتخاب کنید (مرحلهٔ ۳ از ۷):\n\n"
                "این عنوان در بالای پیام هشدار اصلی نمایش داده می‌شود."
            )
            return text, keyboards.title_keyboard("wiz:mt", self._wizard_presets("main"))
        if step == "main_title_input":
            return (
                "✏️ عنوان اصلی دلخواه را بنویسید (حداکثر ۱۰۰ کاراکتر):",
                keyboards.cancel_only(),
            )
        if step == "sub_title":
            text = (
                "📝 عنوان هشدار فرعی را انتخاب کنید (مرحلهٔ ۴ از ۷):\n\n"
                "این عنوان در بالای پیام هشدار «نزدیک شدن» نمایش داده می‌شود."
            )
            return text, keyboards.title_keyboard("wiz:st", self._wizard_presets("sub"))
        if step == "sub_title_input":
            return (
                "✏️ عنوان فرعی دلخواه را بنویسید (حداکثر ۱۰۰ کاراکتر):",
                keyboards.cancel_only(),
            )
        if step == "proximity_pips":
            default = self._settings.get("default_proximity_pips")
            default_int: int | None = None
            try:
                if Decimal(str(default)) == int(Decimal(str(default))):
                    default_int = int(Decimal(str(default)))
            except Exception:  # noqa: BLE001
                default_int = None
            text = (
                "📏 فاصلهٔ هشدار فرعی (پیپ) را انتخاب کنید (مرحلهٔ ۵ از ۷):\n\n"
                "وقتی قیمت به این فاصله از سطح هدف برسد، پیام «هشدار نزدیک شدن» ارسال می‌شود."
            )
            return text, keyboards.pips_keyboard([2, 5, 10, 20], default_int)
        if step == "proximity_custom":
            return (
                "✏️ فاصلهٔ دلخواه را بر حسب پیپ وارد کنید (عدد مثبت تا ۱۰۰۰):",
                keyboards.cancel_only(),
            )
        if step == "enabled":
            return (
                "🔔 آیا هشدار پس از ثبت فعال باشد؟ (مرحلهٔ ۶ از ۷)",
                keyboards.enabled_keyboard(),
            )
        # confirm
        summary = templates.format_alert_summary(
            target_price=data.get("target_price") or "0",
            direction=data.get("direction") or "SELL",
            main_title=data.get("main_title") or "",
            sub_title=data.get("sub_title") or "",
            proximity_pips=data.get("proximity_pips") or "0",
            enabled=bool(data.get("enabled", True)),
        )
        text = f"📋 خلاصهٔ هشدار (مرحلهٔ ۷ از ۷)\n\n{summary}\n\nآیا این هشدار ثبت شود؟"
        return text, keyboards.confirm_keyboard()

    def _start_wizard(self, chat_id: int, message_id: int | None) -> None:
        default_pips = Decimal(str(self._settings.get("default_proximity_pips")))
        data = {
            "symbol": "XAUUSD",
            "target_price": None,
            "direction": None,
            "main_title": "",
            "sub_title": "",
            "proximity_pips": str(default_pips),
            "enabled": True,
        }
        self._save_state(chat_id, "add_alert", "target_price", data)
        text, markup = self._wizard_prompt("target_price", data)
        self._render(chat_id, message_id, text, markup)

    def _wizard_goto(
        self, chat_id: int, message_id: int | None, data: dict, step: str
    ) -> None:
        self._save_state(chat_id, "add_alert", step, data)
        text, markup = self._wizard_prompt(step, data)
        self._render(chat_id, message_id, text, markup)

    def _handle_wizard_text(self, chat_id: int, user_id: int | None, text: str, state) -> None:
        data = json.loads(state.data_json)
        step = state.step

        def reprompt(error: str) -> None:
            prompt_text, markup = self._wizard_prompt(step, data)
            self._send(chat_id, f"❌ {html.escape(error)}\n\n{prompt_text}", markup)

        try:
            if step == "target_price":
                data["target_price"] = str(
                    parse_price(text, min_price=self._env.price_min, max_price=self._env.price_max)
                )
                self._wizard_goto(chat_id, None, data, "direction")
            elif step == "main_title_input":
                data["main_title"] = validate_title(text, field_label="عنوان اصلی")
                self._wizard_goto(chat_id, None, data, "sub_title")
            elif step == "sub_title_input":
                data["sub_title"] = validate_title(text, field_label="عنوان فرعی")
                self._wizard_goto(chat_id, None, data, "proximity_pips")
            elif step == "proximity_custom":
                data["proximity_pips"] = str(parse_proximity_pips(text))
                self._wizard_goto(chat_id, None, data, "enabled")
            elif step == "direction":
                data["direction"] = parse_direction(text).value
                self._wizard_goto(chat_id, None, data, "main_title")
            elif step == "main_title":
                data["main_title"] = (
                    "" if text.strip() == "بدون عنوان" else validate_title(text, field_label="عنوان اصلی")
                )
                self._wizard_goto(chat_id, None, data, "sub_title")
            elif step == "sub_title":
                data["sub_title"] = (
                    "" if text.strip() == "بدون عنوان" else validate_title(text, field_label="عنوان فرعی")
                )
                self._wizard_goto(chat_id, None, data, "proximity_pips")
            elif step == "proximity_pips":
                data["proximity_pips"] = str(parse_proximity_pips(text))
                self._wizard_goto(chat_id, None, data, "enabled")
            elif step == "enabled":
                lowered = normalize_digits(text).strip().lower()
                if lowered in _TRUE_WORDS:
                    data["enabled"] = True
                elif lowered in _FALSE_WORDS:
                    data["enabled"] = False
                else:
                    raise ValidationError("لطفاً یکی از گزینه‌های «فعال» یا «غیرفعال» را بفرستید.")
                self._wizard_goto(chat_id, None, data, "confirm")
            else:  # confirm step: buttons only
                self._send(
                    chat_id,
                    "برای ثبت نهایی از دکمهٔ «✅ تأیید و ثبت» استفاده کنید.",
                    keyboards.confirm_keyboard(),
                )
        except ValidationError as exc:
            reprompt(exc.message)

    def _confirm_wizard(self, chat_id: int, message_id: int | None, user_id: int | None, data: dict) -> None:
        try:
            alert = self._alerts.create_alert(
                owner_chat_id=chat_id,
                owner_user_id=user_id,
                target_price=data.get("target_price"),
                direction=data.get("direction"),
                main_title=data.get("main_title") or "",
                sub_title=data.get("sub_title") or "",
                proximity_pips=data.get("proximity_pips"),
                enabled=bool(data.get("enabled", True)),
            )
        except UserError as exc:
            self._render(
                chat_id,
                message_id,
                f"❌ {html.escape(exc.message)}",
                keyboards.inline_keyboard(
                    [[("🔁 تلاش دوباره", "wiz:confirm"), ("❌ لغو", "wiz:cancel")]]
                ),
            )
            return
        self._clear_state(chat_id)
        summary = templates.format_alert_summary(
            target_price=alert.target_price,
            direction=alert.direction,
            main_title=alert.main_title,
            sub_title=alert.sub_title,
            proximity_pips=alert.proximity_pips,
            enabled=alert.enabled,
        )
        note = (
            "هشدار فعال است و در اولین قیمت معتبر ارزیابی می‌شود."
            if alert.enabled
            else "هشدار غیرفعال ثبت شد؛ هر زمان خواستید آن را فعال کنید."
        )
        self._render(
            chat_id,
            message_id,
            f"✅ هشدار #{alert.id} با موفقیت ثبت شد.\n\n{summary}\n\n{note}",
            keyboards.wizard_success_keyboard(alert.id),
        )

    def _resolve_title(self, token: str, presets: list[str]) -> str:
        if token == "none":
            return ""
        if token.isdigit():
            index = int(token)
            if 0 <= index < len(presets):
                return presets[index]
        return ""

    def _cb_wizard(self, chat_id: int, message_id: int | None, user_id: int | None, parts: list[str]) -> None:
        action = parts[1] if len(parts) > 1 else ""
        if action == "cancel":
            self._clear_state(chat_id)
            self._render(chat_id, message_id, "❌ عملیات لغو شد.", self._menu(chat_id, user_id))
            return
        state = self._get_state(chat_id)
        if state is None or state.flow != "add_alert":
            self._render(
                chat_id,
                message_id,
                "⏳ این گفتگو منقضی شده است. لطفاً از منو دوباره شروع کنید.",
                self._menu(chat_id, user_id),
            )
            return
        if self._state_expired(state):
            self._clear_state(chat_id)
            self._render(
                chat_id,
                message_id,
                "⏳ زمان این مرحله به پایان رسید. لطفاً دوباره از منو شروع کنید.",
                self._menu(chat_id, user_id),
            )
            return
        data = json.loads(state.data_json)

        if action == "dir":
            data["direction"] = parse_direction(parts[2]).value
            self._wizard_goto(chat_id, message_id, data, "main_title")
        elif action == "mt":
            token = parts[2]
            if token == "custom":
                self._wizard_goto(chat_id, message_id, data, "main_title_input")
            else:
                data["main_title"] = self._resolve_title(token, self._wizard_presets("main"))
                self._wizard_goto(chat_id, message_id, data, "sub_title")
        elif action == "st":
            token = parts[2]
            if token == "custom":
                self._wizard_goto(chat_id, message_id, data, "sub_title_input")
            else:
                data["sub_title"] = self._resolve_title(token, self._wizard_presets("sub"))
                self._wizard_goto(chat_id, message_id, data, "proximity_pips")
        elif action == "pips":
            token = parts[2]
            if token == "custom":
                self._wizard_goto(chat_id, message_id, data, "proximity_custom")
            else:
                data["proximity_pips"] = str(parse_proximity_pips(token))
                self._wizard_goto(chat_id, message_id, data, "enabled")
        elif action == "en":
            data["enabled"] = parts[2] == "1"
            self._wizard_goto(chat_id, message_id, data, "confirm")
        elif action == "edit":
            step = parts[2]
            if step not in WIZARD_STEPS:
                return
            self._wizard_goto(chat_id, message_id, data, step)
        elif action == "confirm":
            self._confirm_wizard(chat_id, message_id, user_id, data)

    # ================================================================== alerts views
    def _view_keyboard(self, alert, chat_id: int) -> dict:
        back = "alert:page:0" if alert.owner_chat_id == chat_id else "alert:all:0"
        return keyboards.alert_view_keyboard(alert, back_callback=back)

    def _show_alerts(self, chat_id: int, message_id: int | None, *, page: int) -> None:
        page_obj = self._alerts.list_alerts(chat_id, page=page)
        text = templates.format_alerts_list(page_obj, tz_name=self._tz())
        markup = keyboards.alerts_list_keyboard(
            page_obj, is_admin=self._is_admin(chat_id), show_all=False
        )
        self._render(chat_id, message_id, text, markup)

    def _show_all_alerts(self, chat_id: int, message_id: int | None, *, page: int) -> None:
        page_obj = self._alerts.list_all_alerts(page=page)
        text = templates.format_alerts_list(page_obj, tz_name=self._tz(), show_all=True)
        markup = keyboards.alerts_list_keyboard(page_obj, is_admin=True, show_all=True)
        self._render(chat_id, message_id, text, markup)

    def _show_status(self, chat_id: int, message_id: int | None) -> None:
        status = self._prices.status()
        text = templates.format_status_message(
            status,
            active_alerts=self._alerts.count_active_alerts(chat_id),
            tz_name=self._tz(),
            price_field=str(self._settings.get("price_field")),
        )
        markup = keyboards.inline_keyboard(
            [[("🔄 به‌روزرسانی", "menu:status"), ("🏠 منو", "menu:help")]]
        )
        self._render(chat_id, message_id, text, markup)

    def _show_alert_view(self, chat_id: int, message_id: int | None, alert, *, prefix: str = "") -> None:
        text = templates.format_alert_view(
            alert, tz_name=self._tz(), show_owner=alert.owner_chat_id != chat_id
        )
        if prefix:
            text = prefix + "\n\n" + text
        self._render(chat_id, message_id, text, self._view_keyboard(alert, chat_id))

    def _edit_value_prompt(self, alert_id: int, field: str, *, error: str | None = None) -> tuple[str, dict]:
        alert = self._alerts.get_alert(alert_id)
        if alert is None:
            raise UserError("هشدار مورد نظر پیدا نشد.")
        if field == "target_price":
            current = format_price(Decimal(str(alert.target_price)))
        elif field == "proximity_pips":
            current = f"{format_distance(Decimal(str(alert.proximity_pips)))} پیپ"
        elif field == "direction":
            current = templates.direction_label(alert.direction)
        elif field == "main_title":
            current = alert.main_title or "بدون عنوان"
        elif field == "sub_title":
            current = alert.sub_title or "بدون عنوان"
        else:
            current = str(getattr(alert, field, "-"))
        label = templates.FIELD_LABELS.get(field, field)
        hint = _FIELD_HINTS.get(field, "")
        text = f"✏️ ویرایش «{label}» هشدار #{alert_id}\n\nمقدار فعلی: {html.escape(str(current))}\n"
        if hint:
            text += f"({hint})\n"
        text += "\nمقدار جدید را وارد کنید:"
        if error:
            text = f"❌ {html.escape(error)}\n\n{text}"
        markup = keyboards.inline_keyboard([[("❌ انصراف", f"alert:view:{alert_id}")]])
        return text, markup

    def _handle_edit_input(self, chat_id: int, user_id: int | None, text: str, state) -> None:
        data = json.loads(state.data_json)
        alert_id = int(data["alert_id"])
        field = data["field"]
        is_admin = self._is_admin(chat_id, user_id)
        try:
            self._alerts.get_alert_for(alert_id, chat_id, is_admin=is_admin)
            value = text.strip()
            if field in ("main_title", "sub_title") and value in ("بدون عنوان", "-", "—"):
                value = ""
            if field == "direction":
                alert = self._alerts.update_alert(
                    alert_id, actor_chat_id=chat_id, is_admin=is_admin, direction=value
                )
            elif field == "enabled":
                lowered = normalize_digits(value).lower()
                if lowered in _TRUE_WORDS:
                    enabled = True
                elif lowered in _FALSE_WORDS:
                    enabled = False
                else:
                    raise ValidationError("لطفاً «فعال» یا «غیرفعال» بفرستید.")
                alert = self._alerts.toggle_alert(
                    alert_id, actor_chat_id=chat_id, enabled=enabled, is_admin=is_admin
                )
            else:
                alert = self._alerts.update_alert(
                    alert_id, actor_chat_id=chat_id, is_admin=is_admin, **{field: value}
                )
        except UserError as exc:
            prompt_text, markup = self._edit_value_prompt(alert_id, field, error=exc.message)
            self._send(chat_id, prompt_text, markup)
            return
        self._clear_state(chat_id)
        self._send(chat_id, "✅ ویرایش انجام شد.", None)
        self._show_alert_view(chat_id, None, alert)

    def _cb_alert(self, chat_id: int, message_id: int | None, user_id: int | None, parts: list[str]) -> None:
        action = parts[1] if len(parts) > 1 else ""
        is_admin = self._is_admin(chat_id, user_id)

        if action == "page":
            self._clear_state(chat_id)
            self._show_alerts(chat_id, message_id, page=int(parts[2]))
            return
        if action == "all":
            if not is_admin:
                self._render(chat_id, message_id, "⛔ این بخش فقط برای ادمین‌ها است.", self._menu(chat_id, user_id))
                return
            self._clear_state(chat_id)
            self._show_all_alerts(chat_id, message_id, page=int(parts[2]))
            return

        alert_id = int(parts[2])
        if action == "view":
            self._clear_state(chat_id)
            alert = self._alerts.get_alert_for(alert_id, chat_id, is_admin=is_admin)
            self._show_alert_view(chat_id, message_id, alert)
        elif action == "toggle":
            alert = self._alerts.get_alert_for(alert_id, chat_id, is_admin=is_admin)
            alert = self._alerts.toggle_alert(
                alert_id, actor_chat_id=chat_id, enabled=not alert.enabled, is_admin=is_admin
            )
            note = "✅ هشدار فعال شد." if alert.enabled else "⏸ هشدار غیرفعال شد."
            self._show_alert_view(chat_id, message_id, alert, prefix=note)
        elif action == "reactivate":
            alert = self._alerts.toggle_alert(
                alert_id, actor_chat_id=chat_id, enabled=True, is_admin=is_admin
            )
            self._show_alert_view(
                chat_id,
                message_id,
                alert,
                prefix="🔄 هشدار فعال‌سازی مجدد شد و وضعیت آن «در انتظار» است.",
            )
        elif action == "delete":
            alert = self._alerts.get_alert_for(alert_id, chat_id, is_admin=is_admin)
            line = templates.format_alert_line(alert, tz_name=self._tz())
            self._render(
                chat_id,
                message_id,
                f"❗ آیا از حذف هشدار #{alert_id} مطمئن هستید؟\n\n{line}\n\nاین عمل قابل بازگشت نیست.",
                keyboards.alert_delete_keyboard(alert_id),
            )
        elif action == "delete_yes":
            self._alerts.delete_alert(alert_id, actor_chat_id=chat_id, is_admin=is_admin)
            self._render(
                chat_id,
                message_id,
                f"🗑 هشدار #{alert_id} حذف شد.",
                keyboards.inline_keyboard(
                    [[("🔙 لیست هشدارها", "alert:page:0"), ("🏠 منو", "menu:help")]]
                ),
            )
        elif action == "delete_no":
            alert = self._alerts.get_alert_for(alert_id, chat_id, is_admin=is_admin)
            self._show_alert_view(chat_id, message_id, alert)
        elif action == "edit":
            alert = self._alerts.get_alert_for(alert_id, chat_id, is_admin=is_admin)
            if len(parts) == 3:
                self._render(
                    chat_id,
                    message_id,
                    f"✏️ ویرایش هشدار #{alert_id}\n\nکدام مورد را می‌خواهید ویرایش کنید؟",
                    keyboards.alert_edit_keyboard(alert_id),
                )
                return
            field = parts[3]
            if field == "direction":
                self._render(
                    chat_id,
                    message_id,
                    f"🧭 جهت جدید هشدار #{alert_id} را انتخاب کنید:\n\nمقدار فعلی: {templates.direction_label(alert.direction)}",
                    keyboards.alert_direction_edit_keyboard(alert_id),
                )
            elif field == "enabled":
                self._render(
                    chat_id,
                    message_id,
                    f"🔔 وضعیت جدید هشدار #{alert_id} را انتخاب کنید:",
                    keyboards.alert_enabled_edit_keyboard(alert_id),
                )
            elif field in ("target_price", "main_title", "sub_title", "proximity_pips"):
                self._save_state(chat_id, "edit_alert", "value", {"alert_id": alert_id, "field": field})
                prompt_text, markup = self._edit_value_prompt(alert_id, field)
                self._render(chat_id, message_id, prompt_text, markup)
            else:
                raise ValidationError("این فیلد قابل ویرایش نیست.")
        elif action == "editv":
            value = parts[3]
            if value in ("BUY", "SELL"):
                alert = self._alerts.update_alert(
                    alert_id, actor_chat_id=chat_id, is_admin=is_admin, direction=value
                )
            elif value in ("0", "1"):
                alert = self._alerts.toggle_alert(
                    alert_id, actor_chat_id=chat_id, enabled=(value == "1"), is_admin=is_admin
                )
            else:
                raise ValidationError("مقدار نامعتبر است.")
            self._show_alert_view(chat_id, message_id, alert, prefix="✅ ویرایش انجام شد.")

    # ================================================================== admin settings
    def _show_settings(self, chat_id: int, message_id: int | None, *, note: str | None = None) -> None:
        values = self._settings.get_all()
        text = templates.format_settings_menu(values, self._settings)
        if note:
            text = note + "\n\n" + text
        self._render(chat_id, message_id, text, keyboards.settings_keyboard(values, self._settings))

    def _choice_prompt(self, key: str) -> tuple[str, dict] | None:
        spec = self._settings.spec(key)
        if key == "price_field":
            return (
                "🧮 قیمت مبنا را انتخاب کنید:\n\nMid = میانهٔ bid/ask (پیش‌فرض)\nLast = آخرین قیمت معامله‌شده",
                keyboards.choice_keyboard(key, [("Mid", "mid"), ("Last", "last")]),
            )
        if key == "web_panel_enabled":
            return (
                "🌐 پنل وب را فعال یا غیرفعال کنید:\n\n"
                "تغییر فوراً اعمال می‌شود؛ در حالت polling سرور پنل بلافاصله باز یا بسته می‌شود.",
                keyboards.choice_keyboard(key, [("فعال", "1"), ("غیرفعال", "0")]),
            )
        if key == "free_plan_mode":
            return (
                "💸 حالت رایگان (پلن رایگان)\n\n"
                "با فعال بودن این حالت، فاصلهٔ دریافت قیمت حداقل 120 ثانیه می‌ماند "
                f"(حدود 720 درخواست در روز از سهمیهٔ رایگان TwelveData با سقف {TWELVEDATA_FREE_DAILY_LIMIT} درخواست). "
                "بنابراین استفاده از ربات رایگان می‌ماند.\n\n"
                "اگر خودتان فاصلهٔ دریافت قیمت را کمتر از 120 ثانیه بگذارید، این حالت به‌طور خودکار خاموش می‌شود "
                "و برای جلوگیری از قطع سرویس باید پلن پولی TwelveData بگیرید.\n\n"
                "حالت رایگان فعال باشد؟",
                keyboards.choice_keyboard(
                    key, [("فعال (رایگان ✅)", "1"), ("غیرفعال (نیاز به پلن پولی)", "0")]
                ),
            )
        if spec.kind == "bool":
            return (
                f"{spec.label} را انتخاب کنید:",
                keyboards.choice_keyboard(key, [("فعال", "1"), ("غیرفعال", "0")]),
            )
        return None

    def _handle_settings_input(self, chat_id: int, text: str, state) -> None:
        data = json.loads(state.data_json)
        key = data["key"]
        was_free = bool(self._settings.get("free_plan_mode"))
        try:
            old, new = self._settings.set(key, text, actor=chat_id)
        except ValidationError as exc:
            spec = self._settings.spec(key)
            self._send(
                chat_id,
                f"❌ {html.escape(exc.message)}\n\nمقدار جدید «{spec.label}» را وارد کنید:\n"
                f"(مقدار فعلی: {html.escape(self._settings.display(key))})",
                keyboards.inline_keyboard([[("❌ انصراف", "menu:settings")]]),
            )
            return
        self._clear_state(chat_id)
        spec = self._settings.spec(key)
        note = (
            f"✅ «{spec.label}» از {html.escape(self._settings.display(key, old))} "
            f"به {html.escape(self._settings.display(key, new))} تغییر کرد."
        )
        if (
            key == "price_poll_interval_sec"
            and was_free
            and int(new) < FREE_PLAN_MIN_POLL_INTERVAL_SEC
        ):
            daily = 86400 // max(int(new), 1)
            note += (
                f"\n⚠️ با فاصلهٔ {new} ثانیه، مصرف روزانه حدود {daily} درخواست می‌شود که از سهمیهٔ رایگان "
                f"TwelveData ({TWELVEDATA_FREE_DAILY_LIMIT} درخواست در روز) بیشتر است؛ به همین دلیل "
                "«حالت رایگان» به‌طور خودکار خاموش شد. برای ادامه با این فاصله به پلن پولی TwelveData نیاز دارید."
            )
        if spec.requires_restart:
            note += "\n⚠️ این تنظیم پس از راه‌اندازی مجدد سرویس به‌طور کامل اعمال می‌شود."
        if key == "web_panel_enabled":
            self._sync_panel()
            note += "\n🌐 وضعیت پنل وب فوراً اعمال شد."
        self._send(chat_id, note, None)
        self._show_settings(chat_id, None)

    def _cb_set(self, chat_id: int, message_id: int | None, user_id: int | None, parts: list[str]) -> None:
        if not self._is_admin(chat_id, user_id):
            self._render(chat_id, message_id, "⛔ این بخش فقط برای ادمین‌ها است.", self._menu(chat_id, user_id))
            return
        action = parts[1] if len(parts) > 1 else ""
        if action == "retry_failed":
            if self._notifier is None:
                self._show_settings(chat_id, message_id, note="⚠️ سرویس ارسال در دسترس نیست.")
                return
            count = self._notifier.retry_failed()
            note = (
                f"🔁 {count} پیام ناموفق دوباره در صف ارسال قرار گرفت."
                if count
                else "✅ هیچ پیام ناموفقی برای ارسال دوباره وجود ندارد."
            )
            self._show_settings(chat_id, message_id, note=note)
            return
        if action == "choice":
            key, value = parts[2], parts[3]
            if key == "free_plan_mode":
                enabled = value == "1"
                self._settings.set_free_plan(enabled, actor=chat_id)
                if enabled:
                    note = (
                        "✅ حالت رایگان فعال شد.\n\n"
                        f"⏱ فاصلهٔ دریافت قیمت روی {FREE_PLAN_MIN_POLL_INTERVAL_SEC} ثانیه تنظیم شد "
                        f"(حدود {86400 // FREE_PLAN_MIN_POLL_INTERVAL_SEC} درخواست در روز از سهمیهٔ رایگان "
                        f"TwelveData با سقف {TWELVEDATA_FREE_DAILY_LIMIT} درخواست).\n\n"
                        "تا وقتی این حالت روشن است، فاصلهٔ کمتر از 120 ثانیه مجاز نیست؛ "
                        "اگر فاصله را کمتر بگذارید حالت رایگان خودکار خاموش می‌شود و به پلن پولی TwelveData نیاز دارید."
                    )
                else:
                    interval = int(self._settings.get("price_poll_interval_sec"))
                    daily = 86400 // max(interval, 1)
                    note = "⛔ حالت رایگان خاموش شد."
                    if daily > TWELVEDATA_FREE_DAILY_LIMIT:
                        note += (
                            f"\n\n⚠️ با فاصلهٔ فعلی ({interval} ثانیه) مصرف روزانه حدود {daily} درخواست است "
                            f"که از سهمیهٔ رایگان TwelveData ({TWELVEDATA_FREE_DAILY_LIMIT} در روز) بیشتر است؛ "
                            "برای جلوگیری از قطع سرویس باید پلن پولی TwelveData بگیرید."
                        )
                self._show_settings(chat_id, message_id, note=note)
                return
            old, new = self._settings.set(key, value, actor=chat_id)
            spec = self._settings.spec(key)
            note = (
                f"✅ «{spec.label}» از {html.escape(self._settings.display(key, old))} "
                f"به {html.escape(self._settings.display(key, new))} تغییر کرد."
            )
            if spec.requires_restart:
                note += "\n⚠️ برای اعمال کامل، سرویس را یک‌بار راه‌اندازی مجدد کنید."
            if key == "web_panel_enabled":
                self._sync_panel()
                note += "\n🌐 وضعیت پنل وب فوراً اعمال شد."
            self._show_settings(chat_id, message_id, note=note)
            return
        if action == "defaults_menu":
            values = self._settings.get_all()
            self._render(chat_id, message_id, templates.format_defaults_menu(values), keyboards.defaults_keyboard())
            return
        key = action
        spec = self._settings.spec(key)
        choice = self._choice_prompt(key)
        if choice is not None:
            prompt_text, markup = choice
            self._render(chat_id, message_id, prompt_text, markup)
            return
        self._save_state(chat_id, "settings_set", "value", {"key": key})
        text = (
            f"⚙️ تغییر «{spec.label}»\n\n"
            f"مقدار فعلی: {html.escape(self._settings.display(key))}\n\n"
            "مقدار جدید را وارد کنید:"
        )
        if key == "price_poll_interval_sec" and bool(self._settings.get("free_plan_mode")):
            text += (
                f"\n(در حالت رایگان حداقل {FREE_PLAN_MIN_POLL_INTERVAL_SEC} ثانیه؛ "
                "مقدار کمتر حالت رایگان را خاموش می‌کند و نیاز به پلن پولی TwelveData دارد)"
            )
        elif spec.hint:
            text += f"\n(راهنما: {html.escape(spec.hint)})"
        self._render(
            chat_id,
            message_id,
            text,
            keyboards.inline_keyboard([[("❌ انصراف", "menu:settings")]]),
        )

    def _cb_src_test(self, chat_id: int, message_id: int | None, user_id: int | None) -> None:
        if not self._is_admin(chat_id, user_id):
            self._render(chat_id, message_id, "⛔ این بخش فقط برای ادمین‌ها است.", self._menu(chat_id, user_id))
            return
        results = self._prices.test_sources()
        self._render(
            chat_id,
            message_id,
            templates.format_source_test(results),
            keyboards.back_button("menu:settings", "🔙 بازگشت به تنظیمات"),
        )

    def _cb_logs(self, chat_id: int, message_id: int | None, user_id: int | None) -> None:
        if not self._is_admin(chat_id, user_id):
            self._render(chat_id, message_id, "⛔ این بخش فقط برای ادمین‌ها است.", self._menu(chat_id, user_id))
            return
        events = self._events.recent(20)
        self._render(
            chat_id,
            message_id,
            templates.format_logs(events, tz_name=self._tz()),
            keyboards.back_button("menu:settings", "🔙 بازگشت به تنظیمات"),
        )

    def _show_admins(self, chat_id: int, message_id: int | None, *, note: str | None = None) -> None:
        admins = self._admins.list_admins()
        text = templates.format_admins(admins)
        if note:
            text = note + "\n\n" + text
        self._render(chat_id, message_id, text, keyboards.admins_keyboard(admins))

    def _cb_admins(self, chat_id: int, message_id: int | None, user_id: int | None, parts: list[str]) -> None:
        if not self._is_admin(chat_id, user_id):
            self._render(chat_id, message_id, "⛔ این بخش فقط برای ادمین‌ها است.", self._menu(chat_id, user_id))
            return
        action = parts[1] if len(parts) > 1 else ""
        if action == "list":
            self._clear_state(chat_id)
            self._show_admins(chat_id, message_id)
        elif action == "add":
            self._save_state(chat_id, "admins_add", "value", {})
            self._render(
                chat_id,
                message_id,
                "👥 افزودن ادمین\n\nشناسهٔ عددی چت (chat_id) ادمین جدید را وارد کنید:",
                keyboards.inline_keyboard([[("❌ انصراف", "admins:list")]]),
            )
        elif action == "remove":
            target = int(parts[2])
            self._admins.remove_admin(target, actor=chat_id)
            self._show_admins(chat_id, message_id, note=f"🗑 کاربر {target} از ادمین‌ها حذف شد.")

    def _handle_admins_input(self, chat_id: int, text: str, state) -> None:
        try:
            new_id = parse_chat_id(text)
            self._admins.add_admin(new_id, actor=chat_id)
        except UserError as exc:
            self._send(
                chat_id,
                f"❌ {html.escape(exc.message)}\n\nشناسهٔ عددی چت (chat_id) ادمین جدید را وارد کنید:",
                keyboards.inline_keyboard([[("❌ انصراف", "admins:list")]]),
            )
            return
        self._clear_state(chat_id)
        self._send(chat_id, f"✅ کاربر {new_id} به ادمین‌ها اضافه شد.", None)
        self._show_admins(chat_id, None)

    # ================================================================== callbacks root
    def _handle_callback(self, callback: dict) -> None:
        callback_id = callback.get("id") or ""
        data = callback.get("data") or ""
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        from_user = callback.get("from") or {}
        chat_id = chat.get("id") or from_user.get("id")
        message_id = message.get("message_id")
        user_id = from_user.get("id")
        self._answer(callback_id)
        if not chat_id or not data:
            return

        limit = int(self._settings.get("user_rate_limit_per_min")) * 3
        if not self._rate.allow(chat_id, limit):
            self._warn_rate_limit(chat_id)
            return
        if self._dupes.is_duplicate((chat_id, data)):
            self._events.log(
                EventType.CALLBACK_DUPLICATE.value,
                f"duplicate callback ignored: {data}",
                actor=chat_id,
            )
            return

        parts = data.split(":")
        prefix = parts[0]
        try:
            if prefix == "menu":
                self._cb_menu(chat_id, message_id, user_id, parts)
            elif prefix == "wiz":
                self._cb_wizard(chat_id, message_id, user_id, parts)
            elif prefix == "alert":
                self._cb_alert(chat_id, message_id, user_id, parts)
            elif prefix == "set":
                self._cb_set(chat_id, message_id, user_id, parts)
            elif prefix == "src":
                self._cb_src_test(chat_id, message_id, user_id)
            elif prefix == "logs":
                self._cb_logs(chat_id, message_id, user_id)
            elif prefix == "admins":
                self._cb_admins(chat_id, message_id, user_id, parts)
        except UserError as exc:
            self._render(chat_id, message_id, f"❌ {html.escape(exc.message)}", self._menu(chat_id, user_id))
        except Exception:  # noqa: BLE001
            logger.exception("callback failed: %s", data)
            self._render(
                chat_id,
                message_id,
                "⚠️ خطایی رخ داد. لطفاً دوباره تلاش کنید.",
                self._menu(chat_id, user_id),
            )

    def _cb_menu(self, chat_id: int, message_id: int | None, user_id: int | None, parts: list[str]) -> None:
        action = parts[1] if len(parts) > 1 else "help"
        is_admin = self._is_admin(chat_id, user_id)
        if action == "add":
            self._start_wizard(chat_id, message_id)
            return
        if action == "alerts":
            page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
            self._clear_state(chat_id)
            self._show_alerts(chat_id, message_id, page=page)
            return
        self._clear_state(chat_id)
        if action == "status":
            self._show_status(chat_id, message_id)
        elif action == "settings":
            if not is_admin:
                self._render(chat_id, message_id, "⛔ این بخش فقط برای ادمین‌ها است.", keyboards.main_menu(False))
                return
            self._show_settings(chat_id, message_id)
        elif action == "cancel":
            self._render(chat_id, message_id, "❌ عملیات لغو شد.", keyboards.main_menu(is_admin))
        else:
            self._render(chat_id, message_id, templates.format_help(self._disclaimer()), keyboards.main_menu(is_admin))
