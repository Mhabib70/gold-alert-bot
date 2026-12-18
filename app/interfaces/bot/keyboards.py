"""Inline keyboard builders (pure functions returning Bale/Telegram reply_markup dicts)."""

from __future__ import annotations

from typing import Any, Iterable

Button = tuple[str, str]  # (label, callback_data)
MAX_CALLBACK_BYTES = 64


def inline_keyboard(rows: Iterable[Iterable[Button]]) -> dict[str, Any]:
    keyboard: list[list[dict[str, str]]] = []
    for row in rows:
        buttons = []
        for label, data in row:
            if not data:
                continue
            if len(data.encode("utf-8")) > MAX_CALLBACK_BYTES:
                raise ValueError(f"callback_data exceeds {MAX_CALLBACK_BYTES} bytes: {data}")
            buttons.append({"text": label, "callback_data": data})
        if buttons:
            keyboard.append(buttons)
    return {"inline_keyboard": keyboard}


def back_button(callback: str, label: str = "🔙 بازگشت") -> dict[str, Any]:
    return inline_keyboard([[(label, callback)]])


# --------------------------------------------------------------------------- main menu
def main_menu(is_admin: bool = False) -> dict[str, Any]:
    rows: list[list[Button]] = [
        [("➕ افزودن هشدار", "menu:add")],
        [("📋 لیست هشدارها", "menu:alerts:0"), ("💰 وضعیت قیمت", "menu:status")],
    ]
    second: list[Button] = [("❓ راهنما", "menu:help")]
    if is_admin:
        second.insert(0, ("⚙️ تنظیمات", "menu:settings"))
    rows.append(second)
    rows.append([("❌ لغو", "menu:cancel")])
    return inline_keyboard(rows)


# --------------------------------------------------------------------------- wizard
def cancel_only() -> dict[str, Any]:
    return inline_keyboard([[("❌ لغو", "wiz:cancel")]])


def direction_keyboard() -> dict[str, Any]:
    return inline_keyboard(
        [
            [("🟢 خرید (BUY)", "wiz:dir:BUY")],
            [("🔴 فروش (SELL)", "wiz:dir:SELL")],
            [("❌ لغو", "wiz:cancel")],
        ]
    )


def title_keyboard(prefix: str, presets: list[str]) -> dict[str, Any]:
    rows: list[list[Button]] = []
    for index, preset in enumerate(presets):
        rows.append([(preset, f"{prefix}:{index}")])
    rows.append([("بدون عنوان", f"{prefix}:none")])
    rows.append([("✏️ عنوان دلخواه", f"{prefix}:custom")])
    rows.append([("❌ لغو", "wiz:cancel")])
    return inline_keyboard(rows)


def pips_keyboard(presets: list[int], default: int | None = None) -> dict[str, Any]:
    rows: list[list[Button]] = []
    current: list[Button] = []
    for value in presets:
        label = f"✅ {value} پیپ" if default is not None and value == default else f"{value} پیپ"
        current.append((label, f"wiz:pips:{value}"))
        if len(current) == 2:
            rows.append(current)
            current = []
    if current:
        rows.append(current)
    rows.append([("✏️ عدد دلخواه", "wiz:pips:custom")])
    rows.append([("❌ لغو", "wiz:cancel")])
    return inline_keyboard(rows)


def enabled_keyboard() -> dict[str, Any]:
    return inline_keyboard(
        [
            [("✅ فعال", "wiz:en:1"), ("⏸ غیرفعال", "wiz:en:0")],
            [("❌ لغو", "wiz:cancel")],
        ]
    )


def confirm_keyboard() -> dict[str, Any]:
    return inline_keyboard(
        [
            [("✅ تأیید و ثبت", "wiz:confirm")],
            [("✏️ ویرایش قیمت هدف", "wiz:edit:target_price"), ("✏️ ویرایش جهت", "wiz:edit:direction")],
            [("✏️ ویرایش عنوان اصلی", "wiz:edit:main_title"), ("✏️ ویرایش عنوان فرعی", "wiz:edit:sub_title")],
            [("✏️ ویرایش فاصله", "wiz:edit:proximity_pips"), ("✏️ ویرایش وضعیت", "wiz:edit:enabled")],
            [("❌ لغو", "wiz:cancel")],
        ]
    )


def wizard_success_keyboard(alert_id: int) -> dict[str, Any]:
    return inline_keyboard(
        [
            [("👁 مشاهدهٔ هشدار", f"alert:view:{alert_id}"), ("➕ افزودن هشدار دیگر", "menu:add")],
            [("🏠 منو", "menu:help")],
        ]
    )


# --------------------------------------------------------------------------- alerts management
def alerts_list_keyboard(page_obj: Any, *, is_admin: bool, show_all: bool) -> dict[str, Any]:
    rows: list[list[Button]] = []
    for alert in page_obj.items:
        toggle_icon = "⏸" if alert.enabled else "✅"
        rows.append(
            [
                (f"👁 #{alert.id}", f"alert:view:{alert.id}"),
                (f"✏️ #{alert.id}", f"alert:edit:{alert.id}"),
                (f"🗑 #{alert.id}", f"alert:delete:{alert.id}"),
                (f"{toggle_icon} #{alert.id}", f"alert:toggle:{alert.id}"),
            ]
        )
    nav: list[Button] = []
    prefix = "alert:all" if show_all else "alert:page"
    if page_obj.has_prev:
        nav.append(("⬅️ قبلی", f"{prefix}:{page_obj.page - 1}"))
    if page_obj.has_next:
        nav.append(("➡️ بعدی", f"{prefix}:{page_obj.page + 1}"))
    if nav:
        rows.append(nav)
    if show_all:
        rows.append([("🔙 هشدارهای من", "alert:page:0"), ("🏠 منو", "menu:help")])
    else:
        rows.append([("➕ افزودن هشدار", "menu:add")])
        rows.append([("🏠 منو", "menu:help")])
        if is_admin:
            rows.append([("👥 همهٔ هشدارها", "alert:all:0")])
    return inline_keyboard(rows)


def alert_view_keyboard(alert: Any, *, back_callback: str) -> dict[str, Any]:
    alert_id = alert.id
    toggle: Button = (
        ("⏸ غیرفعال کردن", f"alert:toggle:{alert_id}")
        if alert.enabled
        else ("✅ فعال کردن", f"alert:toggle:{alert_id}")
    )
    return inline_keyboard(
        [
            [("✏️ ویرایش", f"alert:edit:{alert_id}"), toggle],
            [("🔄 فعال‌سازی مجدد", f"alert:reactivate:{alert_id}"), ("🗑 حذف", f"alert:delete:{alert_id}")],
            [("🔙 بازگشت", back_callback)],
        ]
    )


def alert_edit_keyboard(alert_id: int) -> dict[str, Any]:
    return inline_keyboard(
        [
            [("💰 قیمت هدف", f"alert:edit:{alert_id}:target_price"), ("🧭 جهت", f"alert:edit:{alert_id}:direction")],
            [("📝 عنوان اصلی", f"alert:edit:{alert_id}:main_title"), ("📝 عنوان فرعی", f"alert:edit:{alert_id}:sub_title")],
            [("📏 فاصله", f"alert:edit:{alert_id}:proximity_pips"), ("✅ وضعیت", f"alert:edit:{alert_id}:enabled")],
            [("🔙 بازگشت", f"alert:view:{alert_id}")],
        ]
    )


def alert_direction_edit_keyboard(alert_id: int) -> dict[str, Any]:
    return inline_keyboard(
        [
            [("🟢 خرید (BUY)", f"alert:editv:{alert_id}:BUY"), ("🔴 فروش (SELL)", f"alert:editv:{alert_id}:SELL")],
            [("🔙 بازگشت", f"alert:edit:{alert_id}")],
        ]
    )


def alert_enabled_edit_keyboard(alert_id: int) -> dict[str, Any]:
    return inline_keyboard(
        [
            [("✅ فعال", f"alert:editv:{alert_id}:1"), ("⏸ غیرفعال", f"alert:editv:{alert_id}:0")],
            [("🔙 بازگشت", f"alert:edit:{alert_id}")],
        ]
    )


def alert_delete_keyboard(alert_id: int) -> dict[str, Any]:
    return inline_keyboard(
        [
            [("🗑 بله، حذف شود", f"alert:delete_yes:{alert_id}"), ("❌ انصراف", f"alert:view:{alert_id}")],
        ]
    )


# --------------------------------------------------------------------------- admin settings
def settings_keyboard(values: dict[str, Any], settings_service: Any) -> dict[str, Any]:
    field_value = str(values.get("price_field", "mid"))
    web_enabled = bool(values.get("web_panel_enabled", False))
    free_on = bool(values.get("free_plan_mode"))
    return inline_keyboard(
        [
            [
                (
                    "💸 حالت رایگان: فعال ✅" if free_on else "💸 حالت رایگان: غیرفعال ⛔",
                    "set:free_plan_mode",
                )
            ],
            [("⏱ فاصلهٔ دریافت قیمت", "set:price_poll_interval_sec")],
            [("📏 فاصلهٔ پیش‌فرض هشدار فرعی", "set:default_proximity_pips")],
            [("📐 اندازهٔ هر پیپ XAUUSD", "set:pip_size_xauusd")],
            [("🧮 قیمت مبنا: Mid", "set:choice:price_field:mid"), ("Last", "set:choice:price_field:last")],
            [("🔀 ترتیب منابع قیمت", "set:price_source_priority")],
            [("🌍 منطقهٔ زمانی", "set:timezone")],
            [("🌐 پنل وب: فعال", "set:choice:web_panel_enabled:1"), ("غیرفعال", "set:choice:web_panel_enabled:0")],
            [("📝 متن‌های پیش‌فرض", "set:defaults_menu"), ("🧪 تست منابع قیمت", "src:test")],
            [("📜 آخرین لاگ‌ها", "logs:show"), ("👥 مدیریت ادمین‌ها", "admins:list")],
            [("🔁 ارسال دوبارهٔ پیام‌های ناموفق", "set:retry_failed")],
            [("🔙 بازگشت به منو", "menu:help")],
        ]
    )


def defaults_keyboard() -> dict[str, Any]:
    return inline_keyboard(
        [
            [("📝 عنوان اصلی پیش‌فرض", "set:default_main_title")],
            [("📝 عنوان فرعی پیش‌فرض", "set:default_sub_title")],
            [("📝 متن سلب مسئولیت", "set:disclaimer_text")],
            [("🔙 بازگشت به تنظیمات", "menu:settings")],
        ]
    )


def choice_keyboard(key: str, choices: list[tuple[str, str]], *, back: str = "menu:settings") -> dict[str, Any]:
    rows: list[list[Button]] = []
    current: list[Button] = []
    for label, value in choices:
        current.append((label, f"set:choice:{key}:{value}"))
        if len(current) == 2:
            rows.append(current)
            current = []
    if current:
        rows.append(current)
    rows.append([("🔙 بازگشت به تنظیمات", back)])
    return inline_keyboard(rows)


def admins_keyboard(admins: list[Any]) -> dict[str, Any]:
    rows: list[list[Button]] = [[("➕ افزودن ادمین", "admins:add")]]
    for admin in admins:
        if getattr(admin, "source", "db") == "db":
            rows.append([(f"🗑 حذف {admin.chat_id}", f"admins:remove:{admin.chat_id}")])
    rows.append([("🔙 بازگشت به تنظیمات", "menu:settings")])
    return inline_keyboard(rows)
