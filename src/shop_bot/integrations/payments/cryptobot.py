"""CryptoBot (Crypto Pay) fiat invoices.

Every call takes the app token as `config` (`CryptoBotConfig`); without it it is read from the
global settings of the installation, as before. `transport` replaces the network.
"""

import hashlib
import hmac
import json

from shop_bot.integrations.payments.common import (
    Invoice,
    PaymentError,
    PaymentEvent,
    PaymentRejected,
    amount_string,
    minor,
    request_json,
)
from shop_bot.integrations.payments.config import CryptoBotConfig, load, validate_order_context

LABEL = "CryptoBot"
Config = CryptoBotConfig


def headers(config=None):
    return {"Crypto-Pay-API-Token": (config or load(Config)).cryptobot_token.get_secret_value()}


def result(data):
    if data.get("ok") is False:
        raise PaymentRejected("CryptoBot rejected request")
    if data.get("ok") is not True or "result" not in data:
        raise PaymentError("Malformed CryptoBot response")
    return data["result"]


async def create_invoice(order, config=None, transport=None):
    config = config or load(Config)
    validate_order_context(order, config)
    data = await request_json(
        "POST",
        config.base_url + "/createInvoice",
        headers=headers(config),
        json=dict(
            currency_type="fiat",
            fiat=order["currency"],
            amount=amount_string(order["amount_minor"]),
            payload=order["id"],
            expires_in=3600,
        ),
        **_transport(transport),
    )
    try:
        invoice = result(data)
        if not invoice["invoice_id"] or isinstance(invoice["invoice_id"], (bool, list, dict)):
            raise PaymentError("Malformed CryptoBot invoice identity")
        return Invoice(str(invoice["invoice_id"]), invoice["bot_invoice_url"])
    except (KeyError, TypeError):
        raise PaymentError("Malformed CryptoBot invoice") from None


def verify_signature(raw: bytes, signature: str, token: str):
    secret = hashlib.sha256(token.encode()).digest()
    return bool(token and signature) and hmac.compare_digest(
        hmac.new(secret, raw, hashlib.sha256).hexdigest().encode(), signature.encode()
    )


def normalize(invoice):
    if invoice.get("currency_type") != "fiat":
        raise PaymentError("Unexpected CryptoBot currency type")
    return PaymentEvent(
        str(invoice["invoice_id"]),
        invoice["payload"],
        minor(invoice["amount"]),
        invoice["fiat"],
        {"active": "pending", "paid": "paid", "expired": "expired"}[invoice["status"]],
    )


def webhook(data, raw, auth, config=None):
    if not verify_signature(
        raw,
        auth.get("crypto-pay-api-signature", ""),
        (config or load(Config)).cryptobot_token.get_secret_value(),
    ):
        raise PaymentError("Invalid signature")
    # Authenticate and interpret the same bytes. A caller cannot substitute a parsed payload.
    data = json.loads(raw)
    if data.get("update_type") != "invoice_paid":
        return None
    if data["payload"].get("status") != "paid":
        raise PaymentError("Invalid CryptoBot webhook status")
    return normalize(data["payload"])


async def get_payment(order, config=None, transport=None):
    if not order["provider_id"]:
        raise PaymentError("CryptoBot invoice identity requires reconciliation")
    config = config or load(Config)
    validate_order_context(order, config)
    data = await request_json(
        "GET",
        config.base_url + "/getInvoices",
        headers=headers(config),
        params={"invoice_ids": order["provider_id"]},
        **_transport(transport),
    )
    try:
        items = result(data)["items"]
        if len(items) != 1:
            raise ValueError
        return normalize(items[0]), Invoice(
            str(items[0]["invoice_id"]), items[0]["bot_invoice_url"]
        )
    except (KeyError, TypeError, ValueError):
        raise PaymentError("Malformed CryptoBot status") from None


def _transport(transport):
    return {} if transport is None else {"transport": transport}
