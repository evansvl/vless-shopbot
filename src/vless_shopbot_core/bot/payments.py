"""Order and payment screens of row 3.5 (spec 4.5, 8.3, 8.6).

- «Создать заказ» (`CHECKOUT` of the quote screen): `Payments.open` with the stored quote id,
  method and merchant method of the button and its request key, so a second tap of the same
  button shows the same order. Nothing of the order comes from the client but the quote id,
  and the port checks it belongs to this customer.
- Pay by link: `MerchantGateway.request_invoice` gives the provider's link; the order shows
  «Оплатить» and «🔄 Проверить оплату» (`render.CHECK_PAYMENT`), which asks the provider
  through `request_check` and shows the result.
- Stars: the order says the invoice was sent and the bot sends it (`sendInvoice` in XTR, one
  price, `invoice_payload` = payment id, empty provider token, the documents under it).
"""

from __future__ import annotations

import logging
from dataclasses import replace

from aiogram import Router
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
)

from ..conversations import Action, OnAction, OnStable
from ..errors import InvalidInput
from ..middleware import UpdateContext
from ..models import (
    LegalSet,
    MessageRef,
    Payment,
    PaymentRequest,
    Settlement,
)
from ..money.stars import CURRENCY, invoice_amount
from ..render import CHECK_PAYMENT, order_message
from . import ScreenDeps
from .purchase import CHECKOUT
from .ui import label, nav_row

__all__ = ["register"]

log = logging.getLogger(__name__)

_METHODS = ("merchant", "stars")


def register(router: Router, deps: ScreenDeps) -> None:
    payments = Router(name="payments")
    payments.callback_query.register(on_checkout, OnAction(CHECKOUT))
    payments.callback_query.register(on_check, OnStable(CHECK_PAYMENT, owner="payment"))
    router.include_router(payments)


# Order


async def on_checkout(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    """«Создать заказ»: the order of the stored quote, by link or by stars."""
    data = action.data
    method = data.get("m")
    if method not in _METHODS or not data.get("q"):
        raise InvalidInput()
    request = PaymentRequest(
        request_key=str(data.get("key") or ctx.request_key(CHECKOUT)),
        quote_id=str(data["q"]),
        method=method,
        merchant_method=data.get("mm") if method == "merchant" else None,
    )
    payment = await ctx.backends.payments.open(ctx.scope, _customer_id(ctx), request)
    payment = await _with_link(ctx, query, payment)
    legal = await ctx.backends.legal.current(ctx.scope)
    await show_order(ctx, payment, legal)
    if payment.method == "stars" and payment.status == "pending" and not _expired(ctx, payment):
        await send_invoice(ctx, payment, legal)


async def on_check(query: CallbackQuery, ctx: UpdateContext, subject: Payment) -> None:
    """«🔄 Проверить оплату»: asks the provider and shows the order as it is now (spec 4.5)."""
    check = await ctx.backends.merchant.request_check(ctx.scope, subject.id)
    current = await ctx.backends.payments.for_payer(ctx.scope, subject.id, ctx.user.id)
    payment = await _with_link(ctx, query, current or subject)
    legal = await ctx.backends.legal.current(ctx.scope)
    await show_order(ctx, payment, legal, settlement=check.settlement)


async def show_order(
    ctx: UpdateContext,
    payment: Payment,
    legal: LegalSet | None,
    *,
    settlement: Settlement | None = None,
) -> None:
    paid = await _paid_state(ctx, payment, settlement) if payment.status == "succeeded" else None
    timezone = ctx.settings.appearance.timezone
    order = order_message(ctx.texts, timezone, payment, legal, now=ctx.now(), paid=paid)
    await ctx.show(order.text, [*map(list, order.buttons), nav_row(ctx)])


async def _with_link(ctx: UpdateContext, query: CallbackQuery, payment: Payment) -> Payment:
    """A pending link payment with the provider's link; the link may come later (spec 4.5)."""
    if payment.method != "merchant" or payment.status != "pending" or _expired(ctx, payment):
        return payment
    message = query.message
    notice = MessageRef(chat_id=message.chat.id, message_id=message.message_id) if message else None
    if notice is None:
        return payment
    invoice = await ctx.backends.merchant.request_invoice(ctx.scope, payment.id, notice)
    if invoice.status == "ready":
        return replace(payment, confirmation_url=invoice.url, expires_at=invoice.expires_at)
    if invoice.status == "failed":
        log.info("operation=payment_link result=failed reason=%s", invoice.reason)
        return replace(payment, status="failed")
    return payment


async def _paid_state(ctx: UpdateContext, payment: Payment, settlement: Settlement | None) -> str:
    """`order_paid_pending` while the term or the link is still being prepared (spec 8.5)."""
    if settlement is not None and settlement.state == "pending":
        return "order_paid_pending"
    sid = (settlement.subscription_id if settlement else None) or payment.subscription_id
    if sid is not None:
        found = await ctx.backends.subscriptions.get(ctx.scope, _customer_id(ctx), sid)
        if found is not None and found.link_pending:
            return "order_paid_pending"
    return "order_paid_ready"


# Stars


async def send_invoice(ctx: UpdateContext, payment: Payment, legal: LegalSet | None) -> None:
    """The Telegram Stars invoice of the payment, with the documents under it (spec 4.5, 8.6)."""
    texts = ctx.texts
    stars = invoice_amount(payment)
    title = texts("stars_invoice_title")
    rows = [[InlineKeyboardButton(text=f"{texts('button_pay')} {stars} ⭐", pay=True)]]
    if legal is not None:
        for key, doc in (("terms", legal.terms), ("policy", legal.policy)):
            rows.append(
                [InlineKeyboardButton(text=label(key, texts(f"button_{key}")), url=doc.url)]
            )
    await ctx.bot.send_invoice(
        chat_id=ctx.chat_id,
        title=title,
        description=texts("stars_invoice_description", order=payment.id),
        payload=payment.id,
        currency=CURRENCY,
        prices=[LabeledPrice(label=title, amount=stars)],
        provider_token="",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )


def _expired(ctx: UpdateContext, payment: Payment) -> bool:
    return payment.expires_at is not None and ctx.now() >= payment.expires_at


def _customer_id(ctx: UpdateContext) -> str:
    if ctx.customer is None:
        raise InvalidInput()
    return ctx.customer.id
