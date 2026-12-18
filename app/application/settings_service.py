"""Runtime settings stored in the `settings` table, overriding environment defaults."""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Callable
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session, sessionmaker

from app.application.errors import ValidationError
from app.application.events import EventLogger
from app.application.validation import normalize_digits, sanitize_title
from app.config import KNOWN_SOURCES, Settings
from app.domain.enums import EventType
from app.domain.pricing import to_decimal
from app.domain.timeutils import utcnow
from app.infrastructure.db import repositories as repo

# Free-plan guard: at 120s polling the bot uses ~720 requests/day, safely under
# the TwelveData free quota of 800/day.
FREE_PLAN_MIN_POLL_INTERVAL_SEC = 120
TWELVEDATA_FREE_DAILY_LIMIT = 800

_TRUE_WORDS = {"1", "true", "yes", "on", "بله", "فعال", "روشن"}
_FALSE_WORDS = {"0", "false", "no", "off", "خیر", "غیرفعال", "خاموش"}


@dataclass(frozen=True)
class SettingSpec:
    key: str
    kind: str  # int | decimal | bool | str | choice | sources | timezone
    label: str
    default: Any
    minimum: Decimal | int | None = None
    maximum: Decimal | int | None = None
    choices: tuple[str, ...] = ()
    max_length: int | None = None
    hint: str = ""
    requires_restart: bool = False


class SettingsService:
    """Typed access to settings; DB values win over environment defaults."""

    def __init__(
        self, env: Settings, session_factory: sessionmaker[Session], events: EventLogger
    ) -> None:
        self._env = env
        self._session_factory = session_factory
        self._events = events
        self._specs: dict[str, SettingSpec] = self._build_specs(env)

    # ------------------------------------------------------------------ specs
    @staticmethod
    def _build_specs(env: Settings) -> dict[str, SettingSpec]:
        specs = [
            SettingSpec(
                "price_poll_interval_sec",
                "int",
                "⏱ فاصلهٔ دریافت قیمت (ثانیه)",
                env.price_poll_interval_sec,
                minimum=5,
                maximum=3600,
                hint="حداقل ۵ ثانیه (در حالت رایگان حداقل ۱۲۰ ثانیه)",
            ),
            SettingSpec(
                "free_plan_mode",
                "bool",
                "💸 حالت رایگان (پلن رایگان)",
                env.free_plan_mode,
                hint="فاصلهٔ دریافت قیمت را حداقل ۱۲۰ ثانیه نگه می‌دارد تا سهمیهٔ رایگان TwelveData تمام نشود",
            ),
            SettingSpec("default_proximity_pips", "decimal", "📏 فاصلهٔ پیش‌فرض هشدار فرعی (پیپ)", env.default_proximity_pips, minimum=Decimal("0.1"), maximum=Decimal("1000"), hint="عدد مثبت تا ۱۰۰۰"),
            SettingSpec("pip_size_xauusd", "decimal", "📐 اندازهٔ هر پیپ XAUUSD", env.pip_size_xauusd, minimum=Decimal("0.0001"), maximum=Decimal("100"), hint="پیش‌فرض ۰.۱۰"),
            SettingSpec("price_field", "choice", "🧮 قیمت مبنا", env.price_field, choices=("mid", "last"), hint="mid یا last"),
            SettingSpec("price_source_priority", "sources", "🔀 ترتیب منابع قیمت", list(env.source_priority), hint="با کاما جدا کنید؛ مثلاً twelvedata,yahoo"),
            SettingSpec("timezone", "timezone", "🌍 منطقهٔ زمانی", env.timezone, hint="مثلاً Asia/Tehran"),
            SettingSpec("web_panel_enabled", "bool", "🌐 پنل وب", env.web_panel_enabled, hint="فعال/غیرفعال — فوراً اعمال می‌شود"),
            SettingSpec("default_main_title", "str", "📝 عنوان اصلی پیش‌فرض", "سیگنال طلا", max_length=100),
            SettingSpec("default_sub_title", "str", "📝 عنوان فرعی پیش‌فرض", "هشدار قیمت طلا", max_length=100),
            SettingSpec(
                "disclaimer_text",
                "str",
                "📝 متن سلب مسئولیت",
                "این ربات صرفاً ابزار اطلاع‌رسانی است و مشاورهٔ مالی محسوب نمی‌شود. مسئولیت تصمیم‌های معاملاتی با خود شماست.",
                max_length=500,
            ),
            SettingSpec("price_stale_after_sec", "int", "⏳ حداکثر سن قیمت معتبر (ثانیه)", env.price_stale_after_sec, minimum=5, maximum=3600),
            SettingSpec(
                "spike_threshold_pct",
                "decimal",
                "📈 آستانهٔ تغییر غیرعادی (درصد)",
                env.spike_threshold_pct,
                minimum=Decimal("0.1"),
                maximum=Decimal("50"),
            ),
            SettingSpec(
                "spike_reference_max_age_sec",
                "int",
                "🕰 حداکثر سن مرجع تشخیص پرش (ثانیه)",
                env.spike_reference_max_age_sec,
                minimum=60,
                maximum=86400,
                hint="مرجع قدیمی‌تر از این مقدار برای تشخیص پرش نادیده گرفته می‌شود",
            ),
            SettingSpec("admin_alert_cooldown_sec", "int", "🔔 فاصلهٔ هشدار به ادمین (ثانیه)", env.admin_alert_cooldown_sec, minimum=0, maximum=86400),
            SettingSpec("log_retention_days", "int", "🗑 نگهداری لاگ (روز)", env.log_retention_days, minimum=1, maximum=365),
            SettingSpec("max_alerts_per_user", "int", "🔢 حداکثر هشدار فعال هر کاربر", env.max_alerts_per_user, minimum=1, maximum=1000),
            SettingSpec("user_rate_limit_per_min", "int", "🚦 محدودیت پیام کاربر (در دقیقه)", env.user_rate_limit_per_min, minimum=1, maximum=120),
            SettingSpec("outbox_max_attempts", "int", "📤 حداکثر تلاش ارسال پیام", env.outbox_max_attempts, minimum=1, maximum=10),
            SettingSpec("outbox_base_backoff_sec", "int", "⏲ پایهٔ تأخیر تلاش مجدد (ثانیه)", env.outbox_base_backoff_sec, minimum=1, maximum=3600),
        ]
        return {spec.key: spec for spec in specs}

    @property
    def specs(self) -> dict[str, SettingSpec]:
        return dict(self._specs)

    def spec(self, key: str) -> SettingSpec:
        if key not in self._specs:
            raise ValidationError("تنظیم مورد نظر وجود ندارد.")
        return self._specs[key]

    # ------------------------------------------------------------------ read
    def _decode(self, spec: SettingSpec, raw: str) -> Any:
        try:
            value = json.loads(raw)
        except ValueError:
            value = raw
        return self._coerce_stored(spec, value)

    @staticmethod
    def _coerce_stored(spec: SettingSpec, value: Any) -> Any:
        if spec.kind == "int":
            return int(value)
        if spec.kind == "decimal":
            return Decimal(str(value))
        if spec.kind == "bool":
            return bool(value)
        if spec.kind == "sources":
            return list(value) if isinstance(value, list) else [str(value)]
        return str(value)

    def _read(self, key: str) -> Any:
        """Stored/env value without any free-plan adjustment."""
        spec = self.spec(key)
        with self._session_factory() as session:
            row = repo.get_setting_row(session, key)
        if row is None:
            return spec.default
        return self._decode(spec, row.value)

    def _effective(self, key: str, value: Any) -> Any:
        if key == "price_poll_interval_sec" and bool(self._read("free_plan_mode")):
            return max(int(value), FREE_PLAN_MIN_POLL_INTERVAL_SEC)
        return value

    def get(self, key: str) -> Any:
        return self._effective(key, self._read(key))

    def get_all(self) -> dict[str, Any]:
        with self._session_factory() as session:
            rows = repo.all_settings(session)
        result: dict[str, Any] = {}
        for key, spec in self._specs.items():
            if key in rows:
                try:
                    result[key] = self._decode(spec, rows[key])
                except Exception:  # noqa: BLE001 - corrupted row falls back to default
                    result[key] = spec.default
            else:
                result[key] = spec.default
        if result.get("free_plan_mode"):
            result["price_poll_interval_sec"] = max(
                int(result["price_poll_interval_sec"]), FREE_PLAN_MIN_POLL_INTERVAL_SEC
            )
        return result

    def display(self, key: str, value: Any = None) -> str:
        """Human readable value for the admin menu."""
        spec = self.spec(key)
        if value is None:
            value = self.get(key)
        if spec.kind == "bool":
            return "فعال" if value else "غیرفعال"
        if spec.kind == "choice":
            return "Mid" if value == "mid" else ("Last" if value == "last" else str(value))
        if spec.kind == "sources":
            return " → ".join(value) if isinstance(value, list) else str(value)
        if spec.kind == "decimal":
            return format(Decimal(value).normalize(), "f")
        return str(value)

    # ------------------------------------------------------------------ write
    def coerce(self, key: str, raw: Any) -> Any:
        """Validate and convert a raw user value into its stored representation."""
        spec = self.spec(key)
        text = normalize_digits(str(raw)).strip() if raw is not None else ""

        if spec.kind == "int":
            try:
                value = int(text)
            except ValueError as exc:
                raise ValidationError(f"مقدار «{spec.label}» باید یک عدد صحیح باشد.") from exc
            if spec.minimum is not None and value < spec.minimum:
                raise ValidationError(f"مقدار «{spec.label}» نباید کمتر از {spec.minimum} باشد.")
            if spec.maximum is not None and value > spec.maximum:
                raise ValidationError(f"مقدار «{spec.label}» نباید بیشتر از {spec.maximum} باشد.")
            return value

        if spec.kind == "decimal":
            value = to_decimal(text.replace(",", "."))
            if value is None:
                raise ValidationError(f"مقدار «{spec.label}» باید یک عدد باشد.")
            if value <= 0:
                raise ValidationError(f"مقدار «{spec.label}» باید عددی مثبت باشد.")
            if spec.minimum is not None and value < spec.minimum:
                raise ValidationError(f"مقدار «{spec.label}» نباید کمتر از {spec.minimum} باشد.")
            if spec.maximum is not None and value > spec.maximum:
                raise ValidationError(f"مقدار «{spec.label}» نباید بیشتر از {spec.maximum} باشد.")
            return value

        if spec.kind == "bool":
            lowered = text.lower()
            if lowered in _TRUE_WORDS:
                return True
            if lowered in _FALSE_WORDS:
                return False
            raise ValidationError(f"مقدار «{spec.label}» باید فعال یا غیرفعال باشد.")

        if spec.kind == "choice":
            if text not in spec.choices:
                raise ValidationError(
                    f"مقدار «{spec.label}» باید یکی از این گزینه‌ها باشد: {', '.join(spec.choices)}"
                )
            return text

        if spec.kind == "sources":
            parts = [p.strip().lower() for p in text.replace("→", ",").replace(" ", ",").split(",") if p.strip()]
            if not parts:
                raise ValidationError("حداقل یک منبع قیمت باید مشخص شود.")
            unknown = [p for p in parts if p not in KNOWN_SOURCES]
            if unknown:
                raise ValidationError(
                    f"منبع ناشناخته: {', '.join(unknown)}. منابع مجاز: {', '.join(KNOWN_SOURCES)}"
                )
            return list(dict.fromkeys(parts))

        if spec.kind == "timezone":
            try:
                ZoneInfo(text)
            except Exception as exc:  # noqa: BLE001
                raise ValidationError(
                    "منطقهٔ زمانی معتبر نیست. نمونهٔ درست: Asia/Tehran"
                ) from exc
            return text

        # plain string
        cleaned = sanitize_title(text)
        if not cleaned:
            raise ValidationError(f"مقدار «{spec.label}» نمی‌تواند خالی باشد.")
        if spec.max_length is not None and len(cleaned) > spec.max_length:
            raise ValidationError(
                f"مقدار «{spec.label}» نباید بیشتر از {spec.max_length} کاراکتر باشد."
            )
        return cleaned

    def set(self, key: str, raw: Any, *, actor: str | int = "system") -> tuple[Any, Any]:
        """Validate, store and log a setting change. Returns (old_value, new_value)."""
        spec = self.spec(key)
        new_value = self.coerce(key, raw)
        old_value = self.get(key)
        stored = json.dumps(
            str(new_value) if isinstance(new_value, Decimal) else new_value, ensure_ascii=False
        )
        now = utcnow()
        disable_free = (
            key == "price_poll_interval_sec"
            and int(new_value) < FREE_PLAN_MIN_POLL_INTERVAL_SEC
            and bool(self._read("free_plan_mode"))
        )
        with self._session_factory() as session:
            repo.upsert_setting(session, key, stored, now)
            repo.record_event(
                session,
                event_type=EventType.SETTINGS_CHANGED.value,
                message=f"تنظیم «{spec.label}» تغییر کرد",
                level="INFO",
                actor=str(actor),
                payload={"key": key, "old": str(old_value), "new": str(new_value)},
                created_at=now,
            )
            if disable_free:
                repo.upsert_setting(session, "free_plan_mode", json.dumps(False), now)
                repo.record_event(
                    session,
                    event_type=EventType.SETTINGS_CHANGED.value,
                    message="حالت رایگان به‌دلیل کاهش فاصلهٔ دریافت قیمت به‌طور خودکار خاموش شد",
                    level="WARNING",
                    actor=str(actor),
                    payload={"key": "free_plan_mode", "old": "True", "new": "False"},
                    created_at=now,
                )
            session.commit()
        self._events.log(
            EventType.SETTINGS_CHANGED.value,
            f"setting {key}: {old_value} -> {new_value}",
            actor=actor,
            payload={"key": key, "old": str(old_value), "new": str(new_value)},
        )
        if disable_free:
            self._events.log(
                EventType.SETTINGS_CHANGED.value,
                "free_plan_mode: True -> False (poll interval below free-plan minimum)",
                actor=actor,
                payload={"key": "free_plan_mode", "old": "True", "new": "False"},
                persist=False,
            )
        return old_value, new_value

    def set_free_plan(self, enabled: bool, *, actor: str | int = "system") -> list[dict[str, Any]]:
        """Turn the free-plan mode on/off as one atomic bundle.

        Enabling guarantees a poll interval of at least 120s (max ~720
        requests/day, inside TwelveData's 800/day free quota). Returns the list
        of changed settings (empty when nothing changed).
        """
        now = utcnow()
        changes: list[dict[str, Any]] = []
        with self._session_factory() as session:
            current_free = bool(self._read("free_plan_mode"))
            current_interval = int(self._read("price_poll_interval_sec"))
            if enabled:
                if not current_free:
                    repo.upsert_setting(session, "free_plan_mode", json.dumps(True), now)
                    changes.append({"key": "free_plan_mode", "old": False, "new": True})
                if current_interval < FREE_PLAN_MIN_POLL_INTERVAL_SEC:
                    repo.upsert_setting(
                        session,
                        "price_poll_interval_sec",
                        json.dumps(FREE_PLAN_MIN_POLL_INTERVAL_SEC),
                        now,
                    )
                    changes.append(
                        {
                            "key": "price_poll_interval_sec",
                            "old": current_interval,
                            "new": FREE_PLAN_MIN_POLL_INTERVAL_SEC,
                        }
                    )
            else:
                if current_free:
                    repo.upsert_setting(session, "free_plan_mode", json.dumps(False), now)
                    changes.append({"key": "free_plan_mode", "old": True, "new": False})
            for change in changes:
                label = self.spec(change["key"]).label
                repo.record_event(
                    session,
                    event_type=EventType.SETTINGS_CHANGED.value,
                    message=f"تنظیم «{label}» تغییر کرد",
                    level="INFO",
                    actor=str(actor),
                    payload={
                        "key": change["key"],
                        "old": str(change["old"]),
                        "new": str(change["new"]),
                        "via": "free_plan_mode",
                    },
                    created_at=now,
                )
            session.commit()
        for change in changes:
            self._events.log(
                EventType.SETTINGS_CHANGED.value,
                f"setting {change['key']}: {change['old']} -> {change['new']} (free plan bundle)",
                actor=actor,
                payload={
                    "key": change["key"],
                    "old": str(change["old"]),
                    "new": str(change["new"]),
                },
                persist=False,
            )
        return changes

    # ------------------------------------------------------------------ helpers
    def format_default(self, key: str) -> str:
        return self.display(key, self.spec(key).default)
