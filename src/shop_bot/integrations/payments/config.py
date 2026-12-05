"""Validated effective provider settings, shared by clients, UI and diagnostics."""

import hashlib
import json
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, SecretStr, field_validator

from shop_bot.db.settings import get_all_settings


class Credentials(BaseModel):
    @field_validator("*", mode="before")
    @classmethod
    def clean(cls, value):
        if isinstance(value, str):
            value = value.strip()
            if not value or any(ord(c) < 32 or ord(c) > 126 for c in value):
                raise ValueError("Missing or invalid provider setting")
        return value

    def context(self):
        values = self.model_dump(mode="json")
        for name, value in self:
            if isinstance(value, SecretStr):
                values[name] = value.get_secret_value()
        return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


class PlategaConfig(Credentials):
    platega_merchant_id: UUID
    platega_secret: SecretStr
    platega_base_url: Literal["https://app.platega.io"] = "https://app.platega.io"


class CryptoBotConfig(Credentials):
    cryptobot_token: SecretStr
    cryptobot_environment: Literal["mainnet", "testnet"] = "mainnet"

    @property
    def base_url(self):
        host = (
            "pay.crypt.bot" if self.cryptobot_environment == "mainnet" else "testnet-pay.crypt.bot"
        )
        return f"https://{host}/api"


class HeleketConfig(Credentials):
    heleket_merchant_id: UUID
    heleket_api_key: SecretStr


class TelegramStarsConfig(Credentials):
    telegram_bot_token: SecretStr
    telegram_stars_rub_per_star: Decimal = Decimal("1.00")

    @field_validator("telegram_stars_rub_per_star")
    @classmethod
    def positive_rate(cls, value):
        if not value.is_finite() or not Decimal("0.01") <= value <= Decimal("10000"):
            raise ValueError("Invalid Telegram Stars rate")
        return value

    def context(self):
        # The rate is frozen per checkout; changing it must not invalidate already issued invoices.
        return hashlib.sha256(self.telegram_bot_token.get_secret_value().encode()).hexdigest()


def load(model, overrides=None):
    return build(model, get_all_settings() | (overrides or {}))


def build(model, settings):
    """Provider config from the given flat settings only, without the global ones.

    Empty values count as missing, as in `load`; validation errors are those of the model.
    """
    values = {}
    for name in model.model_fields:
        value = settings.get(name)
        if value:
            values[name] = value
    return model(**values)


def validate_order_context(order, config):
    from shop_bot.integrations.payments.common import PaymentRejected

    if order.get("provider_context") and order["provider_context"] != config.context():
        raise PaymentRejected("Provider configuration changed during checkout")
