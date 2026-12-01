"""Heleket: only rechecks and webhooks of invoices made by older versions.

Every call takes the merchant keys as `config` (`HeleketConfig`); without it they are read from
the global settings of the installation, as before. `transport` replaces the network.
"""

import base64
import hashlib
import hmac
import json

from shop_bot.core.config import get_settings
from shop_bot.db.settings import get_setting
from shop_bot.integrations.payments.common import (
    Invoice,
    PaymentError,
    PaymentEvent,
    PaymentRejected,
    amount_string,
    minor,
    request_json,
)
from shop_bot.integrations.payments.config import HeleketConfig, load, validate_order_context

LABEL = "Heleket"
Config = HeleketConfig


async def call(path, payload, order, config=None, transport=None):
    config = config or load(Config)
    validate_order_context(order, config)
    body = serialize(payload)
    data = await request_json(
        "POST",
        "https://api.heleket.com/v1/" + path,
        content=body.encode(),
        headers={
            "merchant": str(config.heleket_merchant_id),
            "sign": sign(body, config.heleket_api_key.get_secret_value()),
            "Content-Type": "application/json",
        },
        **({} if transport is None else {"transport": transport}),
    )
    if data.get("state") not in (0,):
        if data.get("state") is not None:
            raise PaymentRejected("Heleket rejected request")
        raise PaymentError("Malformed Heleket response")
    if not isinstance(data.get("result"), dict):
        raise PaymentError("Malformed Heleket response")
    return data["result"]


def serialize(data):
    # PHP JSON_UNESCAPED_UNICODE preserves insertion order and escapes slashes.
    return (
        json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        .replace("/", "\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def sign(body: str, key: str):
    return hashlib.md5(base64.b64encode(body.encode()) + key.encode()).hexdigest()


def verify_signature(data, key):
    unsigned = dict(data)
    signature = unsigned.pop("sign", "")
    return bool(key and isinstance(signature, str)) and hmac.compare_digest(
        sign(serialize(unsigned), key).encode(), signature.encode()
    )


async def create_invoice(order, config=None, transport=None):
    username = get_setting("telegram_bot_username")
    payload = dict(
        amount=amount_string(order["amount_minor"]),
        currency=order["currency"],
        order_id=order["id"],
        additional_data=order["id"],
        url_callback=get_settings().application_url.rstrip("/") + "/heleket-webhook",
        url_return=f"https://t.me/{username}" if username else get_settings().application_url,
        lifetime=1800,
        accuracy_payment_percent=0,
    )
    data = await call("payment", payload, order, config, transport)
    try:
        return Invoice(data["uuid"], data["url"])
    except (KeyError, TypeError):
        raise PaymentError("Malformed Heleket invoice") from None


def normalize(data):
    status = {
        "paid": "paid",
        "paid_over": "paid",
        "cancel": "canceled",
        "fail": "payment_failed",
        "system_fail": "payment_failed",
        "wrong_amount": "payment_failed",
        "refund_process": "refund_pending",
        "refund_fail": "refund_failed",
        "refund_paid": "refunded",
        "locked": "manual_review",
        "process": "pending",
        "confirm_check": "pending",
        "wrong_amount_waiting": "pending",
        "check": "pending",
    }[data["status"]]
    return PaymentEvent(
        data["uuid"], data["order_id"], minor(data["amount"]), data["currency"], status
    )


def webhook(data, raw, auth, config=None):
    if not verify_signature(data, (config or load(Config)).heleket_api_key.get_secret_value()):
        raise PaymentError("Invalid signature")
    if data.get("type") != "payment":
        raise PaymentError("Unexpected Heleket event type")
    return normalize(data)


async def get_payment(order, config=None, transport=None):
    data = await call("payment/info", dict(order_id=order["id"]), order, config, transport)
    # The info API calls this field payment_status, webhook calls it status.
    event = normalize(dict(data, status=data["payment_status"]))
    return event, Invoice(data["uuid"], data["url"])
