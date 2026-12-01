"""Platega one-time hosted checkout, documented merchant callback authentication.

Every call takes the merchant keys as `config` (`PlategaConfig`); without it they are read from
the global settings of the installation, as before. `transport` replaces the network.
"""

import hmac
import json
from decimal import Decimal
from urllib.parse import quote

from shop_bot.core.config import get_settings
from shop_bot.integrations.payments.common import (
    Invoice,
    PaymentError,
    PaymentEvent,
    amount_string,
    minor,
    request_json,
)
from shop_bot.integrations.payments.config import PlategaConfig, load, validate_order_context

LABEL = "Platega"
Config = PlategaConfig
STATUSES = {
    "PENDING": "pending",
    "CONFIRMED": "paid",
    "CANCELED": "canceled",
    "CHARGEBACKED": "chargeback",
}


def headers(config=None):
    config = config or load(Config)
    return {
        "X-MerchantId": str(config.platega_merchant_id),
        "X-Secret": config.platega_secret.get_secret_value(),
    }


async def create_invoice(order, config=None, transport=None, return_url=None):
    config = config or load(Config)
    validate_order_context(order, config)
    # The API requires a JSON number. Insert an exact decimal literal, never a float.
    payload = dict(
        paymentDetails=dict(currency=order["currency"]),
        description="VLESS Shop Bot",
        payload=order["id"],
        orderId=order["id"],
        metadata=dict(
            userId=str(order["telegram_id"]),
            userName=order["username"] or str(order["telegram_id"]),
        ),
    )
    payload["return"] = payload["failedUrl"] = return_url or get_settings().application_url
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    body = body.replace(
        '"paymentDetails":{',
        '"paymentDetails":{"amount":' + amount_string(order["amount_minor"]) + ",",
        1,
    )
    data = await request_json(
        "POST",
        config.platega_base_url + "/v2/transaction/process",
        headers=headers(config) | {"Content-Type": "application/json"},
        content=body.encode(),
        **_transport(transport),
    )
    try:
        if data["status"] != "PENDING":
            raise ValueError
        return Invoice(data["transactionId"], data["url"])
    except (KeyError, ValueError, TypeError):
        raise PaymentError("Malformed Platega invoice") from None


def normalize(data):
    details = data.get("paymentDetails", data)
    try:
        return PaymentEvent(
            str(data["id"]),
            data.get("payload") or None,
            minor(details["amount"]),
            details["currency"],
            STATUSES[data["status"]],
        )
    except (KeyError, TypeError):
        raise PaymentError("Malformed Platega event") from None


def webhook(data, raw, auth, config=None):
    expected = headers(config)
    if not all(
        hmac.compare_digest(str(auth.get(name.lower(), "")).encode(), value.encode())
        for name, value in expected.items()
    ):
        raise PaymentError("Invalid callback credentials")
    # Preserve the decimal representation of numeric amounts in Platega callbacks.
    return normalize(json.loads(raw, parse_float=Decimal) if raw else data)


async def get_payment(order, config=None, transport=None):
    if not order["provider_id"]:
        raise PaymentError("Platega transaction identity requires reconciliation")
    config = config or load(Config)
    validate_order_context(order, config)
    data = await request_json(
        "GET",
        config.platega_base_url + "/transaction/" + quote(order["provider_id"], safe=""),
        headers=headers(config),
        **_transport(transport),
    )
    return normalize(data), None


def _transport(transport):
    return {} if transport is None else {"transport": transport}
