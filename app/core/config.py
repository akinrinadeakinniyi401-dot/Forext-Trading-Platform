"""Application configuration, read only from environment variables."""
from __future__ import annotations

import os
from functools import lru_cache
from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    admin_telegram_id: int = Field(default=0, description="Numeric Telegram ID of the platform owner")
    telegram_bot_token: str = ""
    telegram_webhook_secret: str = ""  # optional; derived from the bot token if empty
    master_encryption_key: str = ""  # base64 of 32 random bytes
    master_encryption_key_previous: str = ""  # optional, used only during key rotation
    vps_agent_signing_secret: str = ""
    enrollment_token_secret: str = ""
    environment: str = "development"
    trading_mode: str = "demo"  # demo | live
    log_level: str = "INFO"

    data_dir: str = "/var/data"
    database_path: str = ""  # default: <data_dir>/trading_bot.db
    backup_dir: str = ""  # default: <data_dir>/backups

    public_base_url: str = ""  # public https URL of this service (falls back to RENDER_EXTERNAL_URL)
    render_external_url: Optional[str] = None  # provided automatically by Render

    # tuning
    heartbeat_timeout_seconds: int = 90
    slot_reservation_minutes: int = 15      # sliding: refreshed on every linking step
    pending_request_max_days: int = 7
    enrollment_token_ttl_minutes: int = 30
    command_default_ttl_seconds: int = 90
    strategy_interval_seconds: int = 10
    market_data_max_age_seconds: int = 45
    backup_interval_hours: int = 6
    backup_retention: int = 28
    agent_signature_window_seconds: int = 60
    disable_background_tasks: bool = False  # used by tests

    @property
    def db_path(self) -> str:
        return self.database_path or os.path.join(self.data_dir, "trading_bot.db")

    @property
    def backups_path(self) -> str:
        return self.backup_dir or os.path.join(self.data_dir, "backups")

    @property
    def base_url(self) -> str:
        return (self.public_base_url or self.render_external_url or "").rstrip("/")

    @property
    def is_live(self) -> bool:
        return self.trading_mode.lower() == "live"

    def missing_required(self) -> list[str]:
        out = []
        for name in ("telegram_bot_token", "master_encryption_key", "vps_agent_signing_secret",
                     "enrollment_token_secret"):
            if not getattr(self, name):
                out.append(name.upper())
        if not self.admin_telegram_id:
            out.append("ADMIN_TELEGRAM_ID")
        return out


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
