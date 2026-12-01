"""Harness hooks of payments and the merchant gateway (row 2.3).

`seed` stores the provider keys of the standard shop as an installation keeps them (`site:*`
rows: Platega, CryptoBot and the bot token stars need) and answers the shop's provider HTTP
side (`shop.providers`) with `FakeProviders`: invoices are created and reported unpaid until
`provider_paid`. Signed webhooks come from `fakes.signed_payment` with the same keys.
"""

from __future__ import annotations

import json
import weakref
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING

import httpx
from sqlalchemy import select

from shop_bot.standalone.balance import StandaloneBalance
from shop_bot.standalone.payments import StandalonePayments
from sunrise_infrastructure.db import Order, Setting
from vless_shopbot_core.errors import NotFound
from vless_shopbot_core.testing.contracts import NotApplicable

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "payments", "2.3"

MERCHANT_ID = "11111111-1111-4111-8111-111111111111"
SECRET = "test-secret"  # the secret `helpers.signed_payment` signs with
BOT_TOKEN = "7100000001:TEST-standalone-contract-token"
KEYS = {
    "platega_merchant_id": MERCHANT_ID,
    "platega_secret": SECRET,
    "cryptobot_token": SECRET,
    "telegram_bot_token": BOT_TOKEN,
}
PAY_URL = "https://pay.example/invoice"


@dataclass(eq=False)
class FakeProviders:
    """Platega and CryptoBot as the shop's provider transport sees them."""

    invoices: dict[str, dict] = field(default_factory=dict)
    """Provider invoice id → {"order": order id, "amount": decimal string, "currency": ...}."""
    paid: set[str] = field(default_factory=set)
    """Order ids the providers report as paid."""
    fail: bool = False
    """Answer 503: the provider is unavailable."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.fail:
            return httpx.Response(503, json={"message": "unavailable"})
        host, path = request.url.host, request.url.path
        if host == "app.platega.io":
            return self._platega(request, path)
        if host in ("pay.crypt.bot", "testnet-pay.crypt.bot"):
            return self._cryptobot(request, path)
        return httpx.Response(404, json={"message": "unknown provider"})

    def _add(self, order: str, amount: object, currency: str) -> str:
        invoice = str(len(self.invoices) + 1)
        self.invoices[invoice] = {"order": order, "amount": str(amount), "currency": currency}
        return invoice

    def _platega(self, request: httpx.Request, path: str) -> httpx.Response:
        if request.headers.get("X-Secret") != SECRET:
            return httpx.Response(401, json={"message": "bad secret"})
        if request.method == "POST" and path == "/v2/transaction/process":
            body = json.loads(request.content, parse_float=Decimal)
            details = body["paymentDetails"]
            invoice = self._add(body["orderId"], details["amount"], details["currency"])
            return httpx.Response(
                200,
                json={"transactionId": f"plg-{invoice}", "status": "PENDING", "url": _url(invoice)},
            )
        invoice = path.rsplit("/", 1)[-1].removeprefix("plg-")
        if request.method == "GET" and invoice in self.invoices:
            known = self.invoices[invoice]
            return httpx.Response(
                200,
                json={
                    "id": f"plg-{invoice}",
                    "status": "CONFIRMED" if known["order"] in self.paid else "PENDING",
                    "payload": known["order"],
                    "paymentDetails": {"amount": known["amount"], "currency": known["currency"]},
                },
            )
        return httpx.Response(404, json={"message": "not found"})

    def _cryptobot(self, request: httpx.Request, path: str) -> httpx.Response:
        if request.headers.get("Crypto-Pay-API-Token") != SECRET:
            return httpx.Response(401, json={"ok": False})
        if request.method == "POST" and path == "/api/createInvoice":
            body = json.loads(request.content)
            invoice = self._add(body["payload"], body["amount"], body["fiat"])
            result = {"invoice_id": int(invoice), "bot_invoice_url": _url(invoice)}
            return httpx.Response(200, json={"ok": True, "result": result})
        if request.method == "GET" and path == "/api/getInvoices":
            invoice = request.url.params["invoice_ids"]
            known = self.invoices.get(invoice)
            items = []
            if known is not None:
                items.append(
                    {
                        "invoice_id": int(invoice),
                        "payload": known["order"],
                        "status": "paid" if known["order"] in self.paid else "active",
                        "currency_type": "fiat",
                        "fiat": known["currency"],
                        "amount": known["amount"],
                        "bot_invoice_url": _url(invoice),
                    }
                )
            return httpx.Response(200, json={"ok": True, "result": {"items": items}})
        return httpx.Response(404, json={"ok": False})


def _url(invoice: str) -> str:
    return f"{PAY_URL}/{invoice}"


_FAKES: weakref.WeakKeyDictionary[Shop, FakeProviders] = weakref.WeakKeyDictionary()


def providers(shop: Shop) -> FakeProviders:
    """The fake provider side of a seeded shop."""
    return _FAKES[shop]


def ports(shop: Shop) -> StandalonePayments:
    """The shop's payment ports as the provider routes and invoice expiry reach them."""
    return StandalonePayments(shop.ctx)


async def seed(shop: Shop) -> None:
    """Provider keys of the standard shop (Platega, CryptoBot, the stars bot token)."""
    with shop.db.transaction() as session:
        stored = set(session.scalars(select(Setting.key).where(Setting.key.like("site:%"))))
        for name, value in KEYS.items():
            if "site:" + name not in stored:
                session.add(Setting(key="site:" + name, value={"value": value}))
    fake = FakeProviders()
    _FAKES[shop] = fake
    shop.providers.respond = fake


async def provider_paid(shop: Shop, payment_id: str) -> None:
    """The merchant provider now reports this payment as paid."""
    providers(shop).paid.add(payment_id)


async def provider_event(shop: Shop, payment_id: str, kind: str, ref: str, amount_kop: int) -> None:
    """A refund, dispute or won dispute (`kind`) reported by the provider, as its webhook would.

    Topups go through `Balance.provider_event` (row 2.6); events of orders reverse referral
    accruals, which come with the referral journals of orders (row 2.6, part b).
    """
    with shop.db.transaction() as session:
        order = session.get(Order, payment_id)
        if order is None:
            raise NotFound("Платёж не найден.")
        topup = order.kind == "topup"
    if not topup:
        raise NotApplicable(
            "refunds and disputes of orders reverse the referral journals: row 2.6, part b"
        )
    await StandaloneBalance(shop.ctx).provider_event(shop.scope, payment_id, kind, ref, amount_kop)


async def set_payer(shop: Shop, payment_id: str, tg_user_id: int) -> None:
    """Another Telegram account is the payer of this payment."""
    raise NotApplicable(
        "the engine tables keep no payer of a payment (payments.payer_tg_user_id): stage 6"
    )


async def cancel_payment(shop: Shop, payment_id: str) -> None:
    """The system cancels a pending payment."""
    await ports(shop).cancel(shop.scope, payment_id)
