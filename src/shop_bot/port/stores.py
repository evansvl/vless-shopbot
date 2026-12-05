"""Explicit PostgreSQL/Redis deployment settings; never fall back to test databases."""

import re
from urllib.parse import quote

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class StoreSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    postgres_host: str = "postgres"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_db: str = "shopbot"
    postgres_user: str = "shopbot"
    postgres_password: SecretStr = Field(repr=False)
    redis_host: str = "redis"
    redis_port: int = Field(default=6379, ge=1, le=65535)
    redis_password: SecretStr = Field(repr=False)

    @field_validator("postgres_password", "redis_password")
    @classmethod
    def secure_password(cls, value):
        if len(value.get_secret_value()) < 32:
            raise ValueError("Store passwords must contain at least 32 characters.")
        return value

    @field_validator("postgres_host", "redis_host", "postgres_db", "postgres_user")
    @classmethod
    def valid_identifier(cls, value):
        allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-"
        if not value or not value.isascii() or any(c not in allowed for c in value):
            raise ValueError("Invalid store host or identifier.")
        return value

    @field_validator("postgres_db", "postgres_user")
    @classmethod
    def app_identifier(cls, value):
        if value == "postgres" or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]{0,62}", value):
            raise ValueError("Use a dedicated application database and non-superuser role.")
        return value

    def postgres_url(self):
        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )

    def redis_url(self):
        return (
            "redis://:"
            + quote(self.redis_password.get_secret_value(), safe="")
            + f"@{self.redis_host}:{self.redis_port}/0"
        )
