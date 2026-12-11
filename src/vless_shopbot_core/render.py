"""Messages the core renders outside a reply to an update (plan 3.4, spec 8.5).

The hosted worker renders them on a platform event and hands them to `Outbox`, for example the
payment link that was prepared after the bot answered (spec 4.5). The bot shows the same order
message in reply to «Создать заказ» and «Проверить оплату», so a screen and its later notice
look alike. Buttons here are stable (`a:<action>[:<id>]`): they keep working in old messages.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from .callbacks import stable_callback
from .look import card, label, moment_in, rub, section
from .models import (
    Button,
    LegalSet,
    Outgoing,
    Payment,
    PaymentStatus,
    Subscription,
    WithdrawalRequest,
)
from .settings import ShopSettings
from .texts import Html, Texts, html_escape

__all__ = [
    "CHECK_PAYMENT",
    "order_message",
    "payment_link",
    "purchase_success",
    "shop_texts",
    "withdrawal_notice",
]

TextsFn = Callable[..., str]

CHECK_PAYMENT = "check_payment"
"""Stable action of «🔄 Проверить оплату», id is the payment (spec 4.5, 8.3)."""
REFERRAL = "referral"
"""Stable action of the referral section, the button of a withdrawal notice (row 3.11)."""

_SUBSCRIPTIONS = "subscriptions"
_SUPPORT = "support"
_MAIN = "main"
_STATUS = {
    "cancelled": "order_status_cancelled",
    "failed": "order_status_failed",
    "refunded": "order_status_refunded",
    "charged_back": "order_status_refunded",
}


def shop_texts(settings: ShopSettings) -> Texts:
    """The text catalog with the shop's overrides, as `UpdateContext.texts` has it."""
    return Texts(settings.texts.overrides, {"brand": settings.brand.name})


def order_message(
    texts: TextsFn,
    timezone: str,
    payment: Payment,
    legal: LegalSet | None,
    *,
    now: datetime,
    paid: str | None = None,
    paid_text: str | None = None,
) -> Outgoing:
    """«Ваш заказ»: the state of the payment, the documents and what to do next.

    A pending link payment with `confirmation_url` shows «Оплатить» and «Проверить оплату»
    until `expires_at`; a pending stars payment says its invoice was sent. A recorded payment
    shows the text key `paid` (`order_paid_ready` by default, `order_paid_pending` while the
    access is prepared) instead of the summary, or `paid_text` when the caller rendered it (a
    topup: «Баланс пополнен на N»). Navigation rows are the caller's.

    A payment the backend sent to review (row 3.8) offers nothing to pay in any status: a
    recorded one says `order_paid_review` whatever the caller passed, another one
    `order_payment_review` under its summary, without the link, the check or the invoice line.
    """
    expired = payment.expires_at is not None and now >= payment.expires_at
    open_ = payment.status == "pending" and not expired and not payment.review
    url = payment.confirmation_url if open_ else None
    if payment.status == "succeeded" and payment.review:
        parts = [texts("order_paid_review")]
    elif payment.status == "succeeded":
        parts = [paid_text if paid_text is not None else texts(paid or "order_paid_ready")]
    else:
        parts = [_summary(texts, payment, expired)]
        if payment.review:
            parts.append(texts("order_payment_review"))
    if legal is not None:
        parts += [
            f'<a href="{html_escape(legal.terms.url)}">{html_escape(texts("button_terms"))}</a>',
            f'<a href="{html_escape(legal.policy.url)}">{html_escape(texts("button_policy"))}</a>',
        ]
    rows: list[list[Button]] = []
    if url is not None:
        if payment.expires_at is not None:
            until = moment_in(timezone, payment.expires_at)
            parts.append(section("quote_validity", texts("order_pay_until"), until))
        parts.append(texts("order_after_payment"))
        rows.append([Button(label("checkout", texts("button_pay")), url=url, style="success")])
        check = stable_callback(CHECK_PAYMENT, payment.id)
        check_label = label("check_payment", texts("button_check_payment"))
        rows.append([Button(check_label, callback_data=check)])
    elif open_:
        if payment.method == "stars":
            parts.append(texts("stars_invoice", stars=payment.amount_stars))
        elif payment.method == "merchant":
            parts.append(texts("order_link_pending"))
    support = label("support", texts("button_order_support"))
    rows.append([Button(support, callback_data=stable_callback(_SUPPORT))])
    mine = label("subscriptions", texts("button_my_subscriptions"))
    rows.append([Button(mine, callback_data=stable_callback(_SUBSCRIPTIONS))])
    text = card("order_heading", texts("order_title"), "\n\n".join(parts))
    return Outgoing(text=text, buttons=tuple(tuple(row) for row in rows))


def payment_link(
    settings: ShopSettings, payment: Payment, legal: LegalSet | None, *, now: datetime
) -> Outgoing:
    """The order with its link, sent when the provider prepared it later (spec 4.5)."""
    texts = shop_texts(settings)
    order = order_message(texts, settings.appearance.timezone, payment, legal, now=now)
    main = Button(label("main", texts("button_main")), callback_data=stable_callback(_MAIN))
    return Outgoing(text=order.text, buttons=(*order.buttons, (main,)))


def purchase_success(settings: ShopSettings, subscription: Subscription, link: str) -> Outgoing:
    """«Подписка #N готова» with its end and the link, once the panel made it (spec 8.3, 8.5)."""
    texts = shop_texts(settings)
    expires_at = moment_in(settings.appearance.timezone, subscription.expires_at)
    text = texts("subscription_ready", n=subscription.seq, expires_at=expires_at, link=link)
    card_button = Button(
        label("subscriptions", texts("button_my_subscriptions")),
        callback_data=stable_callback(_SUBSCRIPTIONS),
    )
    return Outgoing(text=text, buttons=((card_button,),))


def _summary(texts: TextsFn, payment: Payment, expired: bool) -> str:
    amount = (
        f"{payment.amount_stars} ⭐" if payment.method == "stars" else rub(payment.amount_kop or 0)
    )
    return texts(
        "order_summary",
        order=payment.id,
        status=Html(texts(_status_key(payment.status, expired))),
        amount=amount,
    )


def _status_key(status: PaymentStatus, expired: bool) -> str:
    if status == "pending":
        return "order_status_expired" if expired else "order_status_pending"
    return _STATUS.get(status, "order_status_failed")


def withdrawal_notice(
    settings: ShopSettings, request: WithdrawalRequest, *, closing: bool = False
) -> Outgoing:
    """The customer's notice of the owner's decision on a withdrawal request (spec 4.14).

    paid and rejected (with the reason) carry «Реферальная система»; `closing` is a pending
    request cancelled because the bot is erased («Удаление бота и закрытие команды»). The
    customer's own cancel and a pending request have no notice: `ValueError`.
    """
    texts = shop_texts(settings)
    amount = rub(request.amount_kop)
    if closing:
        if request.status != "cancelled":
            raise ValueError("only a cancelled request is closed with the bot")
        return Outgoing(text=texts("withdraw_closed", amount=amount))
    if request.status == "paid":
        method = texts(f"payout_method_{request.method}")
        text = texts("withdraw_paid", amount=amount, method=method)
    elif request.status == "rejected":
        reason = (request.reason or "").strip().rstrip(".").strip()
        text = texts("withdraw_rejected", amount=amount, reason=reason)
    else:
        raise ValueError(f"no notice for a {request.status} request")
    section = Button(
        label("referral", texts("button_referral")), callback_data=stable_callback(REFERRAL)
    )
    return Outgoing(text=text, buttons=((section,),))
