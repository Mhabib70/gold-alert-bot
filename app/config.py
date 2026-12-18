"""Application configuration loaded from environment variables and an optional .env file.

Secrets (bot token, API keys) are read ONLY from the environment / .env file and are
never hardcoded. Values that admins can change at runtime are stored in the `settings`
table and take precedence over the defaults defined here (see `SettingsService`).
"""

from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

UpdateMode = Literal["polling", "webhook"]
PriceField = Literal["mid", "last"]

KNOWN_SOURCES = (
    "goldapi_free",
    "twelvedata",
    "okx_xaut",
    "bybit_xaut",
    "alphavantage",
    "metalpriceapi",
    "goldapi",
    "yahoo",
)


class Settings(BaseSettings):
    """Runtime settings. Every value can be overridden with an environment variable."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Bale bot ---------------------------------------------------------
    bale_bot_token: str = ""
    bale_api_base_url: str = "https://tapi.bale.ai"
    bale_update_mode: UpdateMode = "polling"
    bale_webhook_url: str = ""
    bale_webhook_secret: str = ""
    admin_chat_ids: str = ""

    # --- Database ---------------------------------------------------------
    database_url: str = "sqlite:///./data/app.db"

    # --- Price polling ----------------------------------------------------
    price_poll_interval_sec: int = Field(default=15, ge=5)
    default_proximity_pips: Decimal = Field(default=Decimal("10"), gt=0)
    pip_size_xauusd: Decimal = Field(default=Decimal("0.10"), gt=0)
    price_source_priority: str = (
        "twelvedata,okx_xaut,bybit_xaut,goldapi_free,alphavantage,metalpriceapi,goldapi,yahoo"
    )
    # When on, the effective poll interval is kept at >= 120s so the free
    # TwelveData plan (800 requests/day) is never exhausted by the bot.
    free_plan_mode: bool = True
    price_field: PriceField = "mid"
    price_stale_after_sec: int = Field(default=60, gt=0)
    price_min: Decimal = Field(default=Decimal("100"), gt=0)
    price_max: Decimal = Field(default=Decimal("10000"), gt=0)
    spike_threshold_pct: Decimal = Field(default=Decimal("5"), gt=0)
    price_snapshots_keep: int = Field(default=1000, ge=10)
    price_request_timeout_sec: float = Field(default=5.0, gt=0, le=30)
    price_request_attempts: int = Field(default=2, ge=1, le=5)
    source_rate_limit_per_min: int = Field(default=6, ge=1)
    source_rate_burst: int = Field(default=3, ge=1)

    # --- Alerts / outbox --------------------------------------------------
    max_alerts_per_user: int = Field(default=50, ge=1)
    user_rate_limit_per_min: int = Field(default=20, ge=1)
    outbox_worker_interval_sec: int = Field(default=2, ge=1)
    outbox_max_attempts: int = Field(default=5, ge=1)
    outbox_base_backoff_sec: int = Field(default=5, ge=1)
    outbox_claim_timeout_sec: int = Field(default=120, ge=10, le=3600)
    admin_alert_cooldown_sec: int = Field(default=900, ge=0)
    # A reference price older than this is ignored for spike detection, so a
    # >5% market move while the bot was offline can never lock prices out.
    spike_reference_max_age_sec: int = Field(default=3600, ge=60)

    # --- Conversation -----------------------------------------------------
    conversation_timeout_sec: int = Field(default=600, ge=30)

    # --- Display ----------------------------------------------------------
    timezone: str = "Asia/Tehran"

    # --- Web panel (optional) ---------------------------------------------
    web_panel_enabled: bool = False
    web_panel_host: str = "127.0.0.1"
    web_panel_port: int = Field(default=8080, ge=1, le=65535)
    web_admin_token: str = ""
    web_session_ttl_sec: int = Field(default=43200, ge=60)

    # --- Price source API keys -------------------------------------------
    twelvedata_api_key: str = ""
    alphavantage_api_key: str = ""
    metalpriceapi_key: str = ""
    goldapi_key: str = ""

    # --- Logging / maintenance -------------------------------------------
    log_level: str = "INFO"
    log_json: bool = False
    log_retention_days: int = Field(default=30, ge=1)
    cleanup_interval_sec: int = Field(default=3600, ge=60)

    # --- Operations (lock, heartbeat, backups) ---------------------------
    instance_lock_path: str = ""
    heartbeat_file: str = "./data/heartbeat"
    db_backup_enabled: bool = True
    db_backup_dir: str = "./data/backups"
    db_backup_keep: int = Field(default=7, ge=1, le=60)
    db_backup_interval_sec: int = Field(default=86400, ge=300)

    @field_validator("admin_chat_ids")
    @classmethod
    def _validate_admin_chat_ids(cls, value: str) -> str:
        parts = [part.strip() for part in str(value).split(",") if part.strip()]
        cleaned: list[str] = []
        for part in parts:
            try:
                cleaned.append(str(int(part)))
            except ValueError as exc:
                raise ValueError(
                    "ADMIN_CHAT_IDS must be a comma-separated list of numeric chat ids"
                ) from exc
        return ",".join(dict.fromkeys(cleaned))

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except Exception as exc:  # noqa: BLE001 - re-raised as ValueError
            raise ValueError(f"Unknown timezone: {value}") from exc
        return value

    @field_validator("price_source_priority")
    @classmethod
    def _validate_priority(cls, value: str) -> str:
        names = [part.strip().lower() for part in value.split(",") if part.strip()]
        if not names:
            raise ValueError("PRICE_SOURCE_PRIORITY must contain at least one source")
        unknown = [name for name in names if name not in KNOWN_SOURCES]
        if unknown:
            raise ValueError(f"Unknown price source(s): {', '.join(unknown)}")
        return ",".join(dict.fromkeys(names))

    @property
    def admin_ids(self) -> list[int]:
        """Admin chat/user ids parsed from ADMIN_CHAT_IDS (validated above)."""
        return [int(part.strip()) for part in self.admin_chat_ids.split(",") if part.strip()]

    @property
    def source_priority(self) -> list[str]:
        return [p.strip().lower() for p in self.price_source_priority.split(",") if p.strip()]

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@lru_cache
def get_settings() -> Settings:
    """Cached settings instance (use `get_settings.cache_clear()` in tests)."""
    return Settings()
