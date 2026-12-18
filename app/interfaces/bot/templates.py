"""Pure message templates (all user-facing texts are Persian / RTL, HTML parse mode).

Every dynamic value that can contain user input (titles, error strings, ...) is
HTML-escaped so `parse_mode="HTML"` never fails.
"""

from __future__ import annotations

import html
from decimal import Decimal

from app.domain.enums import AlertStatus, Direction
from app.domain.pricing import format_distance, format_price
from app.domain.timeutils import to_local

DISCLAIMER_DEFAULT = (
    "این ربات صرفاً ابزار اطلاع‌رسانی است و مشاورهٔ مالی محسوب نمی‌شود. "
    "مسئولیت تصمیم‌های معاملاتی با خود شماست."
)

DIRECTION_META: dict[str, dict[str, str]] = {
    Direction.SELL.value: {"fa": "فروش", "en": "SELL", "emoji": "🔴", "main_emoji": "📉"},
    Direction.BUY.value: {"fa": "خرید", "en": "BUY", "emoji": "🟢", "main_emoji": "📈"},
}

STATUS_LABELS: dict[str, str] = {
    AlertStatus.PENDING.value: "⏳ در انتظار",
    AlertStatus.PROXIMITY_SENT.value: "⚠️ هشدار نزدیکی ارسال شد",
    AlertStatus.TRIGGERED.value: "✅ فعال شد",
    AlertStatus.DISABLED.value: "⏸ غیرفعال",
}

SOURCE_STATUS_LABELS: dict[str, str] = {
    "ok": "✅ سالم",
    "error": "❌ خطا",
    "rate_limited": "⏳ محدود (Rate Limit)",
}

FIELD_LABELS: dict[str, str] = {
    "target_price": "قیمت هدف",
    "direction": "جهت",
    "main_title": "عنوان اصلی",
    "sub_title": "عنوان فرعی",
    "proximity_pips": "فاصلهٔ هشدار فرعی (پیپ)",
    "enabled": "وضعیت",
}


def _direction_key(direction: Direction | str) -> str:
    return direction.value if isinstance(direction, Direction) else str(direction)


def direction_label(direction: Direction | str) -> str:
    """e.g. ``فروش (SELL) 🔴``."""
    meta = DIRECTION_META[_direction_key(direction)]
    return f"{meta['fa']} ({meta['en']}) {meta['emoji']}"


def status_label(status: AlertStatus | str) -> str:
    return STATUS_LABELS.get(_direction_key(status), str(status))


def with_disclaimer(body: str, disclaimer: str | None) -> str:
    text = (disclaimer or "").strip() or DISCLAIMER_DEFAULT
    return f"{body}\n\n{text}"


# --------------------------------------------------------------------------- alert messages
def format_proximity_body(
    *,
    sub_title: str,
    price: Decimal,
    target_price: Decimal,
    distance_pips: Decimal,
    direction: Direction | str,
) -> str:
    """Body of the proximity (sub) alert, exactly matching the reference template."""
    meta = DIRECTION_META[_direction_key(direction)]
    lines: list[str] = []
    title = (sub_title or "").strip()
    if title:
        lines.append(html.escape(title))
    lines.append("⚠️ هشدار نزدیک شدن به سیگنال ⚠️")
    lines.append("")
    lines.append(f"قیمت فعلی : {format_price(price)}")
    lines.append(f"سطح هشدار اصلی : {format_price(target_price)}")
    lines.append(f"فاصله تا سطح اصلی : {format_distance(distance_pips)} پیپ")
    lines.append(f"اقدام احتمالی : {meta['fa']} ({meta['en']}) {meta['emoji']}")
    lines.append("منتظر رسیدن قیمت به سطح اصلی باشید. ⏳")
    return "\n".join(lines)


def format_triggered_body(
    *,
    main_title: str,
    target_price: Decimal,
    direction: Direction | str,
) -> str:
    """Body of the main (triggered) alert, exactly matching the reference template."""
    meta = DIRECTION_META[_direction_key(direction)]
    lines: list[str] = []
    title = (main_title or "").strip()
    if title:
        lines.append(html.escape(title))
    lines.append(f"سیگنال معاملاتی فعال شد! {meta['main_emoji']}")
    lines.append(f"قیمت اونس به سطح هشدار {format_price(target_price)} رسید. ⚠️")
    lines.append(f"اقدام معاملاتی : {meta['fa']} ({meta['en']}) {meta['emoji']}")
    return "\n".join(lines)


def build_proximity_message(
    *,
    sub_title: str,
    price: Decimal,
    target_price: Decimal,
    distance_pips: Decimal,
    direction: Direction | str,
    disclaimer: str | None = None,
) -> str:
    body = format_proximity_body(
        sub_title=sub_title,
        price=price,
        target_price=target_price,
        distance_pips=distance_pips,
        direction=direction,
    )
    return with_disclaimer(body, disclaimer)


def build_triggered_message(
    *,
    main_title: str,
    target_price: Decimal,
    direction: Direction | str,
    disclaimer: str | None = None,
) -> str:
    body = format_triggered_body(
        main_title=main_title, target_price=target_price, direction=direction
    )
    return with_disclaimer(body, disclaimer)


class TemplateMessageBuilder:
    """Adapter implementing `application.ports.MessageBuilder` using the templates above."""

    def proximity(self, *, alert: object, price: Decimal, distance_pips: Decimal, disclaimer: str) -> str:
        return build_proximity_message(
            sub_title=getattr(alert, "sub_title", ""),
            price=price,
            target_price=Decimal(str(getattr(alert, "target_price"))),
            distance_pips=distance_pips,
            direction=getattr(alert, "direction"),
            disclaimer=disclaimer,
        )

    def triggered(self, *, alert: object, disclaimer: str) -> str:
        return build_triggered_message(
            main_title=getattr(alert, "main_title", ""),
            target_price=Decimal(str(getattr(alert, "target_price"))),
            direction=getattr(alert, "direction"),
            disclaimer=disclaimer,
        )


# --------------------------------------------------------------------------- general texts
def format_start(disclaimer: str | None) -> str:
    body = (
        "👋 سلام! به ربات هشدار قیمت طلا (XAUUSD) خوش آمدید.\n\n"
        "با این ربات می‌توانید سطح‌های قیمتی دلخواه تعیین کنید و وقتی قیمت جهانی اونس طلا "
        "به آن‌ها نزدیک شد یا رسید، پیام هشدار دریافت کنید.\n\n"
        "از دکمه‌های زیر استفاده کنید یا دستور /help را بفرستید."
    )
    return with_disclaimer(body, disclaimer)


def format_help(disclaimer: str | None) -> str:
    body = (
        "❓ راهنمای ربات هشدار قیمت XAUUSD\n\n"
        "دستورها:\n"
        "• /start — شروع و منوی اصلی\n"
        "• /add_alert — افزودن هشدار جدید (یا «افزودن هشدار»)\n"
        "• /alerts — لیست هشدارها (یا «لیست هشدارها»)\n"
        "• /status — وضعیت قیمت و منابع (یا «وضعیت قیمت»)\n"
        "• /settings — تنظیمات (فقط ادمین)\n"
        "• /cancel — لغو عملیات جاری\n\n"
        "روش کار:\n"
        "۱) قیمت هدف را وارد کنید.\n"
        "۲) جهت را انتخاب کنید: 🟢 خرید (BUY) یعنی هشدار وقتی قیمت به هدف یا پایین‌تر برسد؛ "
        "🔴 فروش (SELL) یعنی هشدار وقتی قیمت به هدف یا بالاتر برسد.\n"
        "۳) عنوان‌های هشدار اصلی و فرعی را انتخاب یا وارد کنید.\n"
        "۴) فاصلهٔ هشدار فرعی را بر حسب پیپ تعیین کنید؛ وقتی قیمت به این فاصله از هدف برسد "
        "یک هشدار «نزدیک شدن» دریافت می‌کنید.\n"
        "۵) پس از رسیدن قیمت به سطح هدف، هشدار اصلی («سیگنال معاملاتی فعال شد») ارسال می‌شود.\n\n"
        "هر هشدار فرعی و اصلی حداکثر یک‌بار ارسال می‌شود. برای ارزیابی مجدد یک هشدار فعال‌شده، "
        "از دکمهٔ «🔄 فعال‌سازی مجدد» استفاده کنید."
    )
    return with_disclaimer(body, disclaimer)


def format_alert_summary(
    *,
    target_price: Decimal | str,
    direction: Direction | str,
    main_title: str,
    sub_title: str,
    proximity_pips: Decimal | str,
    enabled: bool,
) -> str:
    return (
        f"نماد: XAUUSD\n"
        f"قیمت هدف: {format_price(Decimal(str(target_price)))}\n"
        f"جهت: {direction_label(direction)}\n"
        f"عنوان اصلی: {html.escape(main_title) if main_title else 'بدون عنوان'}\n"
        f"عنوان فرعی: {html.escape(sub_title) if sub_title else 'بدون عنوان'}\n"
        f"فاصلهٔ هشدار فرعی: {format_distance(Decimal(str(proximity_pips)))} پیپ\n"
        f"وضعیت: {'✅ فعال' if enabled else '⏸ غیرفعال'}"
    )


def format_alert_line(alert: object, *, tz_name: str, show_owner: bool = False) -> str:
    alert_id = getattr(alert, "id")
    direction = getattr(alert, "direction")
    target = Decimal(str(getattr(alert, "target_price")))
    pips = Decimal(str(getattr(alert, "proximity_pips")))
    status = getattr(alert, "status")
    line = (
        f"#{alert_id} • {direction_label(direction)} • هدف {format_price(target)} • "
        f"فاصله {format_distance(pips)} پیپ • {status_label(status)}"
    )
    if show_owner:
        line += f" • کاربر {getattr(alert, 'owner_chat_id')}"
    return line


def format_alerts_list(page_obj: object, *, tz_name: str, show_all: bool = False) -> str:
    items = list(getattr(page_obj, "items"))
    page = int(getattr(page_obj, "page"))
    pages = int(getattr(page_obj, "pages"))
    total = int(getattr(page_obj, "total"))
    if total == 0:
        if show_all:
            return "📋 هنوز هیچ هشداری توسط کاربران ثبت نشده است."
        return (
            "📋 هنوز هیچ هشداری ثبت نکرده‌اید.\n"
            "برای ساخت اولین هشدار روی «➕ افزودن هشدار» بزنید."
        )
    header = "📋 همهٔ هشدارها" if show_all else "📋 هشدارهای شما"
    lines = [f"{header} (صفحهٔ {page + 1} از {pages} — {total} هشدار)", ""]
    for index, alert in enumerate(items, start=1):
        lines.append(f"{index}. {format_alert_line(alert, tz_name=tz_name, show_owner=show_all)}")
    lines.append("")
    lines.append("دکمه‌های زیر هر هشدار به ترتیب: 👁 مشاهده، ✏️ ویرایش، 🗑 حذف، ⏸/✅ فعال/غیرفعال")
    return "\n".join(lines)


def format_alert_view(alert: object, *, tz_name: str, show_owner: bool = False) -> str:
    alert_id = getattr(alert, "id")
    main_title = getattr(alert, "main_title") or "—"
    sub_title = getattr(alert, "sub_title") or "—"
    lines = [f"🔎 هشدار #{alert_id}", ""]
    if show_owner:
        lines.append(f"مالک: کاربر {getattr(alert, 'owner_chat_id')}")
    lines.extend(
        [
            "نماد: XAUUSD",
            f"قیمت هدف: {format_price(Decimal(str(getattr(alert, 'target_price'))))}",
            f"جهت: {direction_label(getattr(alert, 'direction'))}",
            f"عنوان اصلی: {html.escape(str(main_title))}",
            f"عنوان فرعی: {html.escape(str(sub_title))}",
            f"فاصلهٔ هشدار فرعی: {format_distance(Decimal(str(getattr(alert, 'proximity_pips'))))} پیپ",
            f"وضعیت: {status_label(getattr(alert, 'status'))}",
            f"فعال: {'✅ بله' if getattr(alert, 'enabled') else '⏸ خیر'}",
            f"آخرین قیمت بررسی‌شده: {format_price(getattr(alert, 'last_price')) if getattr(alert, 'last_price') is not None else '—'}",
            f"زمان آخرین بررسی: {to_local(getattr(alert, 'last_checked_at'), tz_name)}",
            f"زمان ارسال هشدار فرعی: {to_local(getattr(alert, 'proximity_sent_at'), tz_name)}",
            f"زمان فعال شدن هشدار اصلی: {to_local(getattr(alert, 'triggered_at'), tz_name)}",
            f"زمان ثبت: {to_local(getattr(alert, 'created_at'), tz_name)}",
        ]
    )
    return "\n".join(lines)


def format_status_message(
    status: dict,
    *,
    active_alerts: int,
    tz_name: str,
    price_field: str,
) -> str:
    quote = status.get("quote")
    price = status.get("price")
    lines = ["💰 وضعیت قیمت XAUUSD", ""]
    if quote is None or price is None:
        lines.append("قیمت معتبری هنوز دریافت نشده است. ⏳")
    else:
        lines.append(f"قیمت فعلی: {format_price(price)}")
        lines.append(f"منبع: {status.get('source') or '-'}")
        basis_offset = status.get("basis_offset")
        raw_price = status.get("raw_price")
        if basis_offset is not None and Decimal(str(basis_offset)) != 0 and raw_price is not None:
            lines.append(
                f"⚖️ منبع پشتیبان فعال است؛ قیمت خام {format_price(raw_price)} با "
                f"هم‌ترازی {basis_offset:+f} نسبت به سطح XAUUSD نمایش داده شده است."
            )
        if status.get("source") == "yahoo":
            lines.append("⚠️ دادهٔ Yahoo حدود ۱۰ دقیقه تأخیر دارد (فیوچرز COMEX).")
        lines.append(f"زمان دریافت: {to_local(status.get('received_at'), tz_name)}")
        lines.append(f"قیمت مبنا: {'Mid' if price_field == 'mid' else 'Last'}")
    lines.append("")
    lines.append("وضعیت منابع:")
    health: dict = status.get("health") or {}
    if not health:
        lines.append("• منبعی پیکربندی نشده است.")
    for name, item in health.items():
        if getattr(item, "last_attempt_at", None) is None:
            lines.append(f"• {name}: — بررسی نشده")
            continue
        label = SOURCE_STATUS_LABELS.get(getattr(item, "status").value, str(getattr(item, "status")))
        error = getattr(item, "last_error", None)
        suffix = f" ({html.escape(str(error))})" if error and label.startswith("❌") else ""
        lines.append(f"• {name}: {label}{suffix}")
    lines.append("")
    lines.append(f"هشدارهای فعال شما: {active_alerts}")
    return "\n".join(lines)


def format_settings_menu(values: dict, settings_service) -> str:
    lines = ["⚙️ تنظیمات ربات (فقط ادمین)", ""]
    menu_keys = [
        "price_poll_interval_sec",
        "default_proximity_pips",
        "pip_size_xauusd",
        "price_field",
        "price_source_priority",
        "timezone",
        "web_panel_enabled",
        "default_main_title",
        "default_sub_title",
    ]
    for key in menu_keys:
        spec = settings_service.spec(key)
        lines.append(f"{spec.label}: {html.escape(settings_service.display(key, values.get(key)))}")
    interval = int(values.get("price_poll_interval_sec") or 0)
    daily = 86400 // max(interval, 1)
    lines.append("")
    if values.get("free_plan_mode"):
        lines.append(
            "💸 حالت رایگان: فعال ✅ — "
            f"فاصلهٔ دریافت قیمت {interval} ثانیه (حدود {daily} درخواست در روز از سهمیهٔ رایگان "
            "TwelveData با سقف 800 درخواست). استفاده از ربات رایگان است."
        )
    else:
        lines.append("💸 حالت رایگان: غیرفعال ⛔")
        if daily > 800:
            lines.append(
                f"⚠️ با فاصلهٔ {interval} ثانیه مصرف روزانه حدود {daily} درخواست است "
                "(بیشتر از سهمیهٔ رایگان TwelveData با سقف 800 در روز) — نیاز به پلن پولی TwelveData."
            )
    lines.append("")
    lines.append("برای تغییر، روی دکمهٔ مربوطه بزنید.")
    return "\n".join(lines)


def format_defaults_menu(values: dict) -> str:
    return (
        "📝 متن‌های پیش‌فرض\n\n"
        f"عنوان اصلی پیش‌فرض: {html.escape(str(values.get('default_main_title', '')) or '—')}\n"
        f"عنوان فرعی پیش‌فرض: {html.escape(str(values.get('default_sub_title', '')) or '—')}\n"
        f"متن سلب مسئولیت: {html.escape(str(values.get('disclaimer_text', '')))}"
    )


def format_source_test(results: list[dict]) -> str:
    lines = ["🧪 نتیجهٔ تست منابع قیمت", ""]
    if not results:
        lines.append("هیچ منبعی برای تست وجود ندارد.")
    for item in results:
        if item["ok"]:
            lines.append(
                f"✅ {item['name']}: {format_price(item['price'])} ({item['latency_ms']}ms)"
            )
        else:
            lines.append(f"❌ {item['name']}: {html.escape(str(item['error']))}")
    return "\n".join(lines)


def format_logs(events: list[object], *, tz_name: str, limit: int = 20) -> str:
    lines = [f"📜 آخرین رویدادها ({limit} مورد)", ""]
    if not events:
        lines.append("رویدادی ثبت نشده است.")
    for event in events:
        when = to_local(getattr(event, "created_at", None), tz_name, fmt="%Y-%m-%d %H:%M:%S")
        message = str(getattr(event, "message", ""))
        if len(message) > 120:
            message = message[:117] + "..."
        lines.append(
            f"{when} | {getattr(event, 'level', 'INFO')} | {getattr(event, 'event_type', '')} | "
            f"{html.escape(message)}"
        )
    return "\n".join(lines)


def format_admins(admins: list[object]) -> str:
    lines = ["👥 فهرست ادمین‌ها", ""]
    if not admins:
        lines.append("ادمینی ثبت نشده است.")
    for admin in admins:
        source = getattr(admin, "source", "db")
        suffix = " (اصلی — از ENV)" if source == "env" else ""
        lines.append(f"• {getattr(admin, 'chat_id')}{suffix}")
    lines.append("")
    lines.append("ادمین‌های اصلی (ENV) قابل حذف نیستند.")
    return "\n".join(lines)
