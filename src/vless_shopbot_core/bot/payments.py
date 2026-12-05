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
  `pre_checkout_query` is checked against the stored payment (`money.stars.checkout_refusal`),
  `stars.scan` is scheduled and then Telegram gets ok. `successful_payment` is recorded once
  by `Payments.settle` (a repeat returns the first result) and `refunded_payment` marks the
  payment refunded. Errors are not caught: a temporary one makes Telegram repeat the update.
- `/paysupport`: how to get money back, with the support ticket; `/terms` and `/privacy` show
  the «Документы» section (spec 8.6).
"""

from __future__ import annotations

import logging
from dataclasses import replace

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)

from ..conversations import Action, OnAction, OnStable
from ..errors import DomainError, InvalidInput
from ..middleware import UpdateContext
from ..models import (
    JobRequest,
    LegalSet,
    MessageRef,
    Payment,
    PaymentFact,
    PaymentRequest,
    Settlement,
)
from ..money.stars import CURRENCY, SCAN_DELAY, checkout_refusal, invoice_amount
from ..render import CHECK_PAYMENT, order_message
from . import ScreenDeps
from .purchase import CHECKOUT
from .start import show_documents
from .support import contact_rows
from .ui import card, label, nav_row

__all__ = ["register"]

log = logging.getLogger(__name__)

_METHODS = ("merchant", "stars")


class UnrecordedStarsPayment(RuntimeError):
    """A `successful_payment` the port refused: the middleware alerts the owner (spec 8.2)."""


def register(router: Router, deps: ScreenDeps) -> None:
    payments = Router(name="payments")
    payments.callback_query.register(on_checkout, OnAction(CHECKOUT))
    payments.callback_query.register(on_check, OnStable(CHECK_PAYMENT, owner="payment"))
    payments.pre_checkout_query.register(on_pre_checkout)
    payments.message.register(on_successful_payment, F.successful_payment)
    payments.message.register(on_refunded_payment, F.refunded_payment)
    payments.message.register(on_paysupport, Command("paysupport"))
    payments.message.register(on_documents, Command("terms", "privacy"))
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


async def on_pre_checkout(query: PreCheckoutQuery, ctx: UpdateContext) -> None:
    """Telegram asks before it charges: only the stored, pending payment of this payer passes."""
    s = ctx.scope
    payment = await ctx.backends.payments.for_payer(s, query.invoice_payload, query.from_user.id)
    refusal = checkout_refusal(
        payment,
        currency=query.currency,
        total_amount=query.total_amount,
        now=ctx.now(),
        accepted=ctx.customer.accepted_terms if ctx.customer else None,
        sales=await ctx.backends.storefront.status(s),
    )
    if refusal is not None or payment is None:
        log.info("operation=stars_pre_checkout result=refused reason=%s", refusal)
        await ctx.bot.answer_pre_checkout_query(
            pre_checkout_query_id=query.id,
            ok=False,
            error_message=ctx.texts("stars_checkout_refused"),
        )
        return
    # The reconciliation is in place before Telegram may charge (spec 4.5).
    job = JobRequest(kind="stars_scan", payment_id=payment.id, run_at=ctx.now() + SCAN_DELAY)
    await ctx.backends.jobs.schedule(s, job)
    await ctx.bot.answer_pre_checkout_query(pre_checkout_query_id=query.id, ok=True)


async def on_successful_payment(message: Message, ctx: UpdateContext) -> None:
    """Telegram charged the payer: recorded once, always, even after our cancel (spec 4.5)."""
    paid = message.successful_payment
    if paid.currency != CURRENCY:
        log.error("operation=stars_payment result=ignored reason=currency")
        return
    fact = PaymentFact(
        source="stars",
        paid_at=ctx.now(),
        amount_stars=paid.total_amount,
        tg_charge_id=paid.telegram_payment_charge_id,
    )
    s = ctx.scope
    try:
        settlement = await ctx.backends.payments.settle(s, paid.invoice_payload, fact)
    except DomainError as error:
        # Telegram already took the stars: a refusal is not the payer's mistake but ours, so it
        # goes to the owner as an alert (spec 4.5), and `stars.scan` records it once fixed.
        raise UnrecordedStarsPayment(error.code) from error
    log.info(
        "operation=stars_payment result=%s payment=%s",
        "repeated" if settlement.repeated else settlement.state,
        paid.invoice_payload,
    )
    payment = await ctx.backends.payments.for_payer(s, paid.invoice_payload, message.from_user.id)
    if payment is not None:
        legal = await ctx.backends.legal.current(s)
        await show_order(ctx, payment, legal, settlement=settlement)


async def on_refunded_payment(message: Message, ctx: UpdateContext) -> None:
    """Telegram returned the stars: the payment becomes refunded once (spec 4.5)."""
    refunded = message.refunded_payment
    await ctx.backends.payments.mark_refunded(
        ctx.scope, refunded.invoice_payload, refunded.telegram_payment_charge_id
    )
    log.info("operation=stars_refund result=recorded payment=%s", refunded.invoice_payload)


# Commands


async def on_paysupport(message: Message, ctx: UpdateContext) -> None:
    """How to get money back, the refunds section and the support ticket (spec 8.3, 8.6, 8.7)."""
    texts = ctx.texts
    legal = await ctx.backends.legal.current(ctx.scope)
    # Without documents (plan 10.13 item 2) there is no refunds section to point to.
    parts = [
        texts("paysupport", link=legal.refund_url) if legal else texts("documents_unavailable")
    ]
    if ctx.settings.payments.stars_enabled:
        parts.append(texts("paysupport_stars"))
    body = "\n\n".join(parts)
    await ctx.send(card("support", texts("support_title"), body), contact_rows(ctx))


async def on_documents(message: Message, ctx: UpdateContext) -> None:
    """`/terms` and `/privacy`: the «Документы» section with both documents (spec 8.6)."""
    await show_documents(message, ctx)


def _expired(ctx: UpdateContext, payment: Payment) -> bool:
    return payment.expires_at is not None and ctx.now() >= payment.expires_at


def _customer_id(ctx: UpdateContext) -> str:
    if ctx.customer is None:
        raise InvalidInput()
    return ctx.customer.id
