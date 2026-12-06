import os
import re
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


def process_env() -> dict[str, str]:
    """The environment as `Settings` reads it: the process environment over `.env`.

    Standalone settings read their env overrides from here, so `ADMIN_TELEGRAM_ID` in `.env`
    means the same to the admin checks as to the owner snapshot (`get_setting`).
    """
    from dotenv import dotenv_values

    path = Path(Settings.model_config.get("env_file") or ".env")
    values = dotenv_values(path) if path.is_file() else {}
    return {**{k: v for k, v in values.items() if v is not None}, **os.environ}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_path: Path = Path("data/users.db")
    legacy_timezone: str = "UTC"
    session_secret: SecretStr = SecretStr("")
    panel_login: str = "admin"
    panel_password: SecretStr = SecretStr("")
    application_url: str = "http://localhost:3002"
    web_host: str = "0.0.0.0"
    web_port: int = Field(default=3002, ge=1, le=65535)
    cookie_secure: bool = False
    bot_autostart: bool = True
    customer_runtime: bool = True
    remnawave_base_url: str = ""
    remnawave_api_token: SecretStr = SecretStr("")
    remnawave_webhook_secret: SecretStr = SecretStr("")
    telegram_bot_token: SecretStr = SecretStr("")
    admin_telegram_id: str = ""
    platega_merchant_id: str = ""
    platega_secret: SecretStr = SecretStr("")
    platega_base_url: str = ""
    cryptobot_token: SecretStr = SecretStr("")
    cryptobot_environment: str = ""
    heleket_merchant_id: str = ""
    heleket_api_key: SecretStr = SecretStr("")
    payment_timeout: float = Field(default=20, ge=1, le=60)

    def validate_startup(self):
        if self.remnawave_webhook_secret.get_secret_value() and not re.fullmatch(
            r"[A-Za-z0-9]{32,256}", self.remnawave_webhook_secret.get_secret_value()
        ):
            raise ValueError("REMNAWAVE_WEBHOOK_SECRET must contain 32-256 ASCII letters/digits")
        if len(self.session_secret.get_secret_value()) < 32:
            raise ValueError("SESSION_SECRET must contain at least 32 characters")
        parts = urlsplit(self.application_url)
        if (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
        ):
            raise ValueError(
                "APPLICATION_URL must be an http(s) URL without credentials, query or fragment"
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()
