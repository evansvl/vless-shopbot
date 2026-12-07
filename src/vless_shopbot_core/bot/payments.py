"""Order and payment screens of row 3.5 (spec 4.5, 8.3, 8.6).

- «Создать заказ» (`CHECKOUT` of the quote screen): `Payments.open` with the stored quote id,
  method and merchant method of the button and its request key, so a second tap of the same
  button shows the same order. Nothing of the order comes from the client but the quote id,
  and the port checks it belongs to this customer.
- Pay by link: `MerchantGateway.request_invoice` gives the provider's link; the order shows
  «Оплатить» and «🔄 Проверить оплату» (`render.CHECK_PAYMENT`), which asks the provider
  through `request_check` and shows the result.
- Stars: the order says the invoice was sent and the bot sends it (`sendInvoice` in XTR, one
  price, `invoice_payload` = payment id, empty provider token, the documents under it), once
  per payment (`Payments.claim_stars_invoice`), so a second invoice cannot charge twice.
  `pre_checkout_query` is checked against the stored payment (`money.stars.checkout_refusal`),
  `stars.scan` is scheduled and then Telegram gets ok. `successful_payment` is recorded once
  by `Payments.settle` (a repeat returns the first result) and `refunded_payment` marks the
  payment refunded. Telegram does not repeat either once we answer, so a fact the port
  refuses or fails on (any error but `ESCAPING`) is kept as a job with the fact
  (`stars_scan` or `stars_refund`, run by `vless_shopbot_core.jobs.run_job`) and the owner gets an alert with the payload and the
  charge, one per charge. Only if neither is stored does the update fail with
  `TemporaryFailure`, so Telegram repeats it. Other temporary errors are not caught either.
- A topup of the main balance (row 3.10, `bot.balance`) is shown and paid the same way
  (`present`); paid, it says «Баланс пополнен на N» with the credit of the ledger, and for
  «Пополнить и оплатить» also the order `Balance.then_paid` names (spec 4.13).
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
from ..errors import DomainError, InvalidInput, TemporaryFailure
from ..middleware import ESCAPING, ContextMisuse, UpdateContext
from ..models import (
    JobKind,
    JobRequest,
    LegalSet,
    MessageRef,
    OwnerEvent,
    Payment,
    PaymentFact,
    PaymentRequest,
    Settlement,
)
from ..money.stars import CURRENCY, SCAN_DELAY, checkout_refusal, invoice_amount
from ..render import CHECK_PAYMENT, order_message
from . import ScreenDeps
from .info import rub
from .purchase import CHECKOUT, refuse_held_target
from .start import show_documents
from .support import await_ticket, contact_rows
from .ui import card, label, nav_row

__all__ = ["register"]

log = logging.getLogger(__name__)

_METHODS = ("merchant", "stars")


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
    await refuse_held_target(ctx, data)
    payment = await ctx.backends.payments.open(ctx.scope, _customer_id(ctx), request)
    await present(ctx, query, payment)


async def present(ctx: UpdateContext, query: CallbackQuery, payment: Payment) -> None:
    """A new order or topup: its link or its stars invoice, once (spec 4.5, 4.13)."""
    payment = await _with_link(ctx, query, payment)
    legal = await ctx.backends.legal.current(ctx.scope)
    await show_order(ctx, payment, legal)
    if payment.method != "stars" or payment.status != "pending" or _expired(ctx, payment):
        return
    if not payment.review:  # nothing to pay while on review (row 3.8)
        await _invoice_once(ctx, payment, legal)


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
    paid = paid_text = None
    # On review `order_message` says so itself, a topup too: received, not credited (row 3.8).
    if payment.status == "succeeded" and not payment.review:
        if payment.kind == "topup":
            paid_text = await _topup_paid(ctx, payment)
        else:
            paid = await _paid_state(ctx, payment, settlement)
    timezone = ctx.settings.appearance.timezone
    order = order_message(
        ctx.texts, timezone, payment, legal, now=ctx.now(), paid=paid, paid_text=paid_text
    )
    await ctx.show(order.text, [*map(list, order.buttons), nav_row(ctx)])


async def _with_link(ctx: UpdateContext, query: CallbackQuery, payment: Payment) -> Payment:
    """A pending link payment with the provider's link; the link may come later (spec 4.5)."""
    if payment.method != "merchant" or payment.status != "pending" or _expired(ctx, payment):
        return payment
    if payment.review:
        return payment  # no link to pay while on review (row 3.8)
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
    """`order_paid_pending` while the term or the link is still being prepared (spec 8.5);
    `order_paid_review` first when the backend sent the paid order to review (row 3.8)."""
    if payment.review:
        return "order_paid_review"
    if settlement is not None and settlement.state == "pending":
        return "order_paid_pending"
    sid = (settlement.subscription_id if settlement else None) or payment.subscription_id
    if sid is not None:
        found = await ctx.backends.subscriptions.get(ctx.scope, _customer_id(ctx), sid)
        if found is not None and found.link_pending:
            return "order_paid_pending"
    return "order_paid_ready"


async def _topup_paid(ctx: UpdateContext, topup: Payment) -> str:
    """«Баланс пополнен на N» with the credit of the ledger, and for «Пополнить и оплатить» the
    order the port says this topup paid (`Balance.then_paid`, spec 4.13)."""
    customer_id = _customer_id(ctx)
    page = await ctx.backends.balance.history(ctx.scope, customer_id)
    credit = next(
        (
            entry.amount_kop
            for entry in page.entries
            if entry.account == "balance" and entry.kind == "topup" and entry.payment_id == topup.id
        ),
        topup.amount_kop,
    )
    amount = rub(credit) if credit is not None else f"{topup.amount_stars} ⭐"
    text = ctx.texts("topup_done", amount=amount)
    if topup.then_pay_quote_id is None:
        return text
    order = await ctx.backends.balance.then_paid(ctx.scope, customer_id, topup.id)
    if order is None or order.status != "succeeded":
        return text  # not paid, or refunded since: as `show_order` shows the order itself
    return f"{text}\n\n{ctx.texts(await _paid_state(ctx, order, None))}"


# Stars


async def send_invoice(ctx: UpdateContext, payment: Payment, legal: LegalSet | None) -> None:
    """The Telegram Stars invoice of the payment, with the documents under it (spec 4.5, 8.6)."""
    texts = ctx.texts
    stars = invoice_amount(payment)
    title = texts("stars_topup_title" if payment.kind == "topup" else "stars_invoice_title")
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


async def _invoice_once(ctx: UpdateContext, payment: Payment, legal: LegalSet | None) -> None:
    """One invoice per payment: a repeated update, a double tap or the same order given again
    by `Payments.open` sends none. The mark is taken back if Telegram did not take the invoice,
    made final once it did; a claim left by a crash in between is taken again after
    `INVOICE_CLAIM_TTL`."""
    if not await ctx.backends.payments.claim_stars_invoice(ctx.scope, payment.id):
        log.info("operation=stars_invoice result=already_sent payment=%s", payment.id)
        return
    try:
        await send_invoice(ctx, payment, legal)
    except BaseException:
        await ctx.backends.payments.release_stars_invoice(ctx.scope, payment.id)
        raise
    try:
        # Final: without it a claim is taken again after `INVOICE_CLAIM_TTL`.
        await ctx.backends.payments.stars_invoice_sent(ctx.scope, payment.id)
    except Exception as error:  # the invoice is out; the claim only stays shorter
        log.error("operation=stars_invoice_sent result=failed error_type=%s", type(error).__name__)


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
    job = JobRequest(
        kind="stars_scan",
        payment_id=payment.id,
        run_at=ctx.now() + SCAN_DELAY,
        payer=query.from_user.id,
    )
    await ctx.backends.jobs.schedule(s, job)
    await ctx.bot.answer_pre_checkout_query(pre_checkout_query_id=query.id, ok=True)


async def on_successful_payment(message: Message, ctx: UpdateContext) -> None:
    """Telegram charged the payer: recorded once, always, even after our cancel (spec 4.5)."""
    paid = message.successful_payment
    if paid.currency != CURRENCY:
        log.error("operation=stars_payment result=ignored reason=currency")
        await _alert_owner(
            ctx,
            f"currency:{paid.telegram_payment_charge_id}",
            "Оплата пришла не в звёздах и не записана",
            paid.invoice_payload,
            paid.telegram_payment_charge_id,
            f"{paid.total_amount} {paid.currency}",
            reason="currency",
        )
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
    except (*ESCAPING, ContextMisuse):
        raise  # Telegram repeats the update
    except Exception as error:
        # Telegram already took the stars and will not repeat the update after 200: a refusal,
        # a database error or a bug, the fact is kept for `stars_scan` to record once fixed,
        # and the owner is told (spec 4.5).
        payer = message.from_user.id
        recorded = await _recorded(ctx, paid.invoice_payload, payer)
        what = _RECORDED_THEN_FAILED if recorded else None
        await _keep(ctx, "stars_scan", paid.invoice_payload, fact, error, payer, what=what)
        await ctx.send(ctx.texts("stars_payment_delayed"), contact_rows(ctx))
        return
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
    try:
        await ctx.backends.payments.mark_refunded(
            ctx.scope, refunded.invoice_payload, refunded.telegram_payment_charge_id
        )
    except (*ESCAPING, ContextMisuse):
        raise
    except Exception as error:
        fact = PaymentFact(
            source="stars",
            paid_at=ctx.now(),
            amount_stars=refunded.total_amount,
            tg_charge_id=refunded.telegram_payment_charge_id,
        )
        payer = message.from_user.id if message.from_user else None
        await _keep(ctx, "stars_refund", refunded.invoice_payload, fact, error, payer)
        return
    log.info("operation=stars_refund result=recorded payment=%s", refunded.invoice_payload)


_KEPT = {
    "stars_scan": "Оплата звёздами не записана, повторим запись",
    "stars_refund": "Возврат звёзд не записан, повторим запись",
}
_RECORDED_THEN_FAILED = (
    "Платёж уже записан, но это списание или шаг после записи не завершены, повторим запись"
)
"""The payment is recorded, yet `settle` failed: a step after the record (the order of «top up
and pay», spec 4.13) or a second charge of the same payment. The payment status cannot tell
which, so the text names both and the fact is kept either way."""
_RECORDED_STATES = frozenset({"succeeded", "refunded", "charged_back"})


async def _recorded(ctx: UpdateContext, payload: str, payer: int) -> bool:
    """Whether the port recorded the charge before it failed; unknown counts as not recorded."""
    try:
        payment = await ctx.backends.payments.for_payer(ctx.scope, payload, payer)
    except Exception as error:
        log.error("operation=stars_recorded result=failed error_type=%s", type(error).__name__)
        return False
    return payment is not None and payment.status in _RECORDED_STATES


async def _keep(
    ctx: UpdateContext,
    kind: JobKind,
    payload: str,
    fact: PaymentFact,
    error: Exception,
    payer: int | None,
    *,
    what: str | None = None,
) -> None:
    """Keeps a stars fact the port refused: a job with the fact and an owner alert.

    Either one is enough: the job retries the fact, the alert carries it to the owner. If
    neither is stored the update fails with `TemporaryFailure` and Telegram repeats it. `what`
    replaces the alert text when the charge was recorded and a later step failed.
    """
    reason = error.code if isinstance(error, DomainError) else type(error).__name__
    log.error(
        "operation=%s result=refused reason=%s payment=%s",
        kind,
        reason,
        payload,
        exc_info=not isinstance(error, DomainError),
    )
    job = JobRequest(kind=kind, payment_id=payload, run_at=ctx.now(), fact=fact, payer=payer)
    kept = True
    try:
        await ctx.backends.jobs.schedule(ctx.scope, job)
    except Exception as failure:
        kept = False
        log.error("operation=%s_keep result=failed error_type=%s", kind, type(failure).__name__)
    alerted = await _alert_owner(
        ctx,
        f"{kind}:{fact.tg_charge_id}",
        what or _KEPT[kind],
        payload,
        fact.tg_charge_id or "",
        f"{fact.amount_stars} ⭐",
        reason=reason,
        payer=payer,
    )
    if not (kept or alerted):
        raise TemporaryFailure("the stars fact was not kept")


async def _alert_owner(
    ctx: UpdateContext,
    key: str,
    what: str,
    payload: str,
    charge: str,
    amount: str,
    *,
    reason: str,
    payer: int | None = None,
) -> bool:
    """An operations alert about one Telegram charge; repeats of the charge send it once."""
    if payer is None and ctx.user is not None:
        payer = ctx.user.id
    event = OwnerEvent(
        kind="operations_attention",
        subject_id=f"stars:{charge}",
        details=(
            ("Что случилось", what),
            ("Платёж", payload),
            ("Списание Telegram", charge),
            ("Сумма", amount),
            ("Плательщик", str(payer) if payer is not None else ""),
            ("Причина", reason),
        ),
    )
    try:
        await ctx.backends.outbox.to_owner(ctx.scope, event, f"stars:{ctx.scope.bot_id}:{key}")
    except Exception as failure:
        log.error("operation=stars_alert result=failed error_type=%s", type(failure).__name__)
        return False
    return True


# Commands


async def on_paysupport(message: Message, ctx: UpdateContext) -> None:
    """How to get money back, the refunds section and the support ticket (spec 8.3, 8.6, 8.7).

    «Напишите сюда»: the next message is a ticket message, as in the «Поддержка» section.
    """
    texts = ctx.texts
    legal = await ctx.backends.legal.current(ctx.scope)
    # Without documents (plan 10.13 item 2) there is no refunds section to point to.
    parts = [
        texts("paysupport", link=legal.refund_url) if legal else texts("paysupport_no_documents")
    ]
    if ctx.settings.payments.stars_enabled:
        parts.append(texts("paysupport_stars"))
    current = await await_ticket(ctx)
    if current is not None:
        parts.append(current)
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
