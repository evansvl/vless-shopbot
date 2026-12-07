"""Telegram Stars invoices and the check before Telegram charges the payer (spec 4.5, 8.6).

Pure functions: the bot reads the payment and the facts from the ports and decides here. The
answer to `pre_checkout_query` is due within 10 seconds, so the check uses stored data only.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

from ..consent import checkout_allowed
from ..errors import Conflict
from ..look import stars
from ..models import LegalEdition, Payment, SalesStatus

MAX_INVOICE_STARS = 100_000
"""Stars one Telegram invoice may ask at most, as the running bot checks it
(`shop_bot.integrations.payments.telegram_stars.MAX_STARS_PER_INVOICE`)."""

__all__ = [
    "CURRENCY",
    "INVOICE_CLAIM_TTL",
    "SCAN_DELAY",
    "MAX_INVOICE_STARS",
    "Refusal",
    "check_invoice_stars",
    "checkout_refusal",
    "invoice_amount",
]

CURRENCY = "XTR"
SCAN_DELAY = timedelta(minutes=10)
"""`stars.scan` runs this long after the ok to `pre_checkout_query` (spec 4.5, 8.10)."""
INVOICE_CLAIM_TTL = timedelta(seconds=60)
"""A claim of a stars invoice not made final this long (a crash before `sendInvoice`) is taken
again by the next «Создать заказ» (`Payments.claim_stars_invoice`, spec 4.5)."""

Refusal = Literal[
    "not_found",
    "not_stars",
    "not_pending",
    "review",
    "expired",
    "currency",
    "amount",
    "terms",
    "closed",
]


def check_invoice_stars(amount_stars: int) -> None:
    """An order paid in stars fits one Telegram invoice: above `MAX_INVOICE_STARS` Telegram
    refuses `sendInvoice`, so `Payments.open` refuses first (`Conflict` stars_invoice_limit)."""
    if amount_stars > MAX_INVOICE_STARS:
        raise Conflict(
            f"Звёздами можно оплатить не больше {stars(MAX_INVOICE_STARS)} за раз. "
            "Выберите другой способ оплаты.",
            "stars_invoice_limit",
        )


def invoice_amount(payment: Payment) -> int:
    """Stars of the invoice: exactly the amount the payment stored from its quote."""
    if payment.method != "stars" or payment.amount_stars is None or payment.amount_stars < 1:
        raise ValueError("a stars invoice needs a stars payment with a positive amount")
    return payment.amount_stars


def checkout_refusal(
    payment: Payment | None,
    *,
    currency: str,
    total_amount: int,
    now: datetime,
    accepted: LegalEdition | None,
    sales: SalesStatus,
) -> Refusal | None:
    """Why Telegram must not charge the payer, or None when it may (spec 4.5, 8.6).

    `payment` is the one found by `invoice_payload` among this payer's payments (None if there
    is none). It must be a pending stars payment, not on review and unexpired, for exactly this
    amount in XTR; the accepted terms must match the invoice's edition or be newer; the bot must
    still sell (a new subscription) or renew (any other order) for stars.
    """
    if payment is None:
        return "not_found"
    if payment.method != "stars" or payment.amount_stars is None:
        return "not_stars"
    if payment.status != "pending":
        return "not_pending"
    if payment.review:
        # An invoice sent before the review is not charged after it (re-audit of 87e52e7).
        return "review"
    if payment.expires_at is None or now >= payment.expires_at:
        return "expired"
    if currency != CURRENCY:
        return "currency"
    if total_amount != payment.amount_stars:
        return "amount"
    if not checkout_allowed(accepted, payment.terms):
        return "terms"
    sells = sales.can_sell_new if payment.kind == "purchase" else sales.can_renew
    if not (sells and sales.stars_ok):
        return "closed"
    return None
