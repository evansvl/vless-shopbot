"""Gateway transport/recovery around durable customer orders.

`Payments` without arguments is the old bot's: provider keys come from the global settings and
stars invoices are sent by `create`. The standalone ports (`shop_bot.standalone.payments`,
row 2.3) pass the keys as a parameter, their HTTP transport and order environment, and
`stars_invoices=False`: the core sends the stars invoice itself, so `create` and `recover` never
send one for them (plan 3.2).
"""

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select, text

from shop_bot.integrations.payments import PROVIDERS
from shop_bot.integrations.payments.common import PaymentError, PaymentRejected, minor
from shop_bot.integrations.payments.config import build, load
from shop_bot.port.models import Checkout, CheckoutEvent
from vless_shopbot_core.errors import DomainError
from vless_shopbot_core.money.bonuses import BonusEntry, on_transition
from vless_shopbot_infrastructure.billing import Billing, VerifiedPayment
from vless_shopbot_infrastructure.db import (
    Account,
    Audit,
    Job,
    Order,
    PromoUse,
    Quote,
    Setting,
    Subscription,
    now,
)

log = logging.getLogger(__name__)
TERMINAL = {"fulfilled", "canceled", "expired", "failed", "invoice_failed", "manual_review"}
PAID = {"paid", "provisioning", "fulfilled"}


RESERVE_RELEASED, RESERVE_RESPENT = "reserve_released", "reserve_respent"
"""`shop_checkout_events` marks: the invoice's reserve was given back, then taken again."""


def release_reserve_in(session, account, order, status="cancelled"):
    """pending → cancelled or failed: the order's bonus, credit and promo reserve go back once
    (spec 4.5 `spend_release`). The caller holds the account lock."""
    if _marked(session, order.id, RESERVE_RELEASED):
        return
    _move_reserve(session, account, order, "pending", status)
    promo = session.get(PromoUse, order.id)
    if promo is not None and promo.state == "reserved":
        promo.state = "released"
    session.add(CheckoutEvent(checkout_id=order.id, status=RESERVE_RELEASED))
    session.flush()


def restore_reserve_in(session, account, order):
    """A released order is fulfilled after all: its reserve is taken again once, before the
    engine spends it (spec 4.5 `spend_late`; the bonus balance may go below zero). Called by
    `Commerce._fulfill` on every path: the ports, the old routes, recovery and the admin."""
    if not _marked(session, order.id, RESERVE_RELEASED) or _marked(
        session, order.id, RESERVE_RESPENT
    ):
        return
    _move_reserve(session, account, order, "cancelled", "succeeded")
    promo = session.get(PromoUse, order.id)
    if promo is not None and promo.state == "released":
        promo.state = "reserved"
    session.add(CheckoutEvent(checkout_id=order.id, status=RESERVE_RESPENT))
    session.flush()


def _marked(session, order_id, status):
    return (
        session.scalar(
            select(CheckoutEvent.id).where(
                CheckoutEvent.checkout_id == order_id, CheckoutEvent.status == status
            )
        )
        is not None
    )


def _move_reserve(session, account, order, prev, new):
    snapshot = session.get(Quote, order.quote_id).snapshot
    bonus = minor(snapshot.get("bonus_amount") or "0")
    spend = BonusEntry(str(account.id), "spend", -bonus, order.id) if bonus else None
    for entry in on_transition(prev, new, spend):
        # spend_release (+x) gives the reserve back, spend_late (-x) takes it again
        account.bonus_reserved -= Decimal(entry.amount_kop) / 100
    credit = Decimal(str(snapshot.get("credit_amount") or "0"))
    if credit:
        account.credit_reserved += credit if new == "succeeded" else -credit


class Payments:
    def __init__(
        self,
        commerce,
        *,
        keys=None,
        transport=None,
        environment="live",
        stars_invoices=True,
        return_url=None,
    ):
        """`keys`: flat provider settings (`platega_secret`, ...) used instead of the global
        ones; `transport`: httpx transport of the providers; `environment`: of the orders this
        instance fulfils; `stars_invoices`: whether `create` sends stars invoices."""
        self.commerce, self.db = commerce, commerce.db
        self.keys, self.transport, self.environment = keys, transport, environment
        self.stars_invoices, self.return_url = stars_invoices, return_url

    def config(self, provider):
        if provider not in PROVIDERS:
            raise PaymentError("Unsupported provider")
        model = PROVIDERS[provider].Config
        return load(model) if self.keys is None else build(model, self.keys)

    def context(self, provider):
        return self.config(provider).context()

    def provider_amount(self, provider, amount, currency):
        if provider == "telegram_stars":
            from shop_bot.integrations.payments.telegram_stars import settlement_amount

            if self.keys is None:
                return settlement_amount(amount, currency)
            return settlement_amount(amount, currency, self.config(provider))
        return None, None

    def options(self, provider, *, create=False, network=True):
        """Keyword arguments of a provider call: none for the global keys, as before.

        `network=False` for `webhook`, which only checks a request and calls nobody.
        """
        if self.keys is None:
            return {}
        options = {"config": self.config(provider)}
        if network and provider != "telegram_stars" and self.transport is not None:
            options["transport"] = self.transport
        if create and provider == "platega" and self.return_url:
            options["return_url"] = self.return_url
        return options

    def _wire_in(self, session, checkout):
        order = session.get(Order, checkout.id)
        account = session.get(Account, order.account_id)
        return {
            "id": checkout.id,
            "provider": checkout.provider,
            "provider_id": checkout.external_id,
            "provider_context": checkout.context,
            "amount_minor": checkout.amount_minor,
            "currency": checkout.currency,
            "provider_amount": checkout.provider_amount,
            "provider_currency": checkout.provider_currency,
            "telegram_id": account.telegram_id,
            "username": account.telegram_username,
        }

    def create(self, identifier):
        with self.db.transaction() as session:
            order = session.scalar(select(Order).where(Order.id == identifier).with_for_update())
            quote = session.get(Quote, order.quote_id)
            existing = session.get(Checkout, order.id)
            # The checkout keeps its provider; quotes of the ports do not name one.
            provider = (
                existing.provider
                if existing is not None
                else (quote.snapshot.get("payment_method") or {}).get("id")
            )
            if order.amount <= 0 or order.status != "awaiting_payment":
                return
            context = self.context(provider)
            checkout = session.get(Checkout, order.id)
            if checkout is None:
                checkout = Checkout(
                    id=order.id,
                    provider=provider,
                    context=context,
                    amount_minor=minor(order.amount),
                    currency=order.currency,
                )
                session.add(checkout)
                session.flush()
            if checkout.context != context or checkout.review:
                raise DomainError("payment_review_required", "Платёж требует сверки.", 409)
            if checkout.state != "prepared":
                return
            if provider == "telegram_stars" and not self.stars_invoices:
                # The core sends the stars invoice from the update (plan 3.2, row 2.3).
                checkout.state = "pending"
                return
            checkout.state, checkout.next_attempt = "creating", now() + timedelta(minutes=2)
            wire = self._wire_in(session, checkout)
            options = self.options(provider, create=True)
        try:
            invoice = asyncio.run(PROVIDERS[provider].create_invoice(wire, **options))
            self.attach(identifier, invoice)
        except Exception as exc:
            with self.db.transaction() as session:
                checkout = session.scalar(
                    select(Checkout).where(Checkout.id == identifier).with_for_update()
                )
                if checkout.state not in PAID and not checkout.review:
                    checkout.state = (
                        "invoice_failed" if isinstance(exc, PaymentRejected) else "unknown"
                    )
                    checkout.last_error = type(exc).__name__
            log.warning(
                "operation=invoice_create checkout_id=%s provider=%s error_type=%s",
                identifier,
                provider,
                type(exc).__name__,
            )

    def attach(self, identifier, invoice):
        with self.db.transaction() as session:
            checkout = session.scalar(
                select(Checkout).where(Checkout.id == identifier).with_for_update()
            )
            already_paid = checkout.state in PAID
            if checkout.external_id not in {None, invoice.id} and not (
                checkout.provider == "telegram_stars" and already_paid
            ):
                raise PaymentError("Conflicting external identity")
            if not already_paid:
                checkout.external_id = invoice.id
            checkout.url = invoice.url
            if checkout.state not in PAID and not checkout.review:
                checkout.state = "pending"
            checkout.next_attempt = now() + timedelta(minutes=1)

    def webhook(self, provider, data, raw, headers):
        if provider not in PROVIDERS:
            raise PaymentError("Unsupported provider")
        event = PROVIDERS[provider].webhook(
            data,
            raw,
            {key.lower(): value for key, value in headers.items()},
            **self.options(provider, network=False),
        )
        if event is not None:
            self.apply(provider, event)
        return event

    def pre_checkout(self, payload, telegram_user_id, amount, currency):
        try:
            amount = int(amount)
            telegram_user_id = str(telegram_user_id)
        except (TypeError, ValueError):
            return False
        with self.db.transaction() as session:
            order = session.get(Order, payload)
            checkout = session.get(Checkout, payload)
            if not order or not checkout or checkout.provider != "telegram_stars":
                return False
            account = session.get(Account, order.account_id)
            quote = session.get(Quote, order.quote_id)
            if (
                account is None
                or quote is None
                or str(account.telegram_id) != telegram_user_id
                or order.status != "awaiting_payment"
                or checkout.review
                or checkout.state not in {"creating", "pending", "unknown"}
                or checkout.context != self.context("telegram_stars")
                or order.currency != "RUB"
                or checkout.currency != "RUB"
                or minor(order.amount) != checkout.amount_minor
                or checkout.provider_currency != "XTR"
                or checkout.provider_amount != amount
                or currency != "XTR"
            ):
                return False
            window = self.commerce._invoice_window_in(session, order, quote)
            return now() <= window[1] if window is not None else quote.expires_at > now()

    def accept_stars_payment(self, payment, telegram_user_id):
        from shop_bot.integrations.payments.telegram_stars import normalize_successful_payment

        event = normalize_successful_payment(payment, telegram_user_id)
        self.apply("telegram_stars", event)

    def apply(self, provider, event, *, allow_prepared=False, on_state=None):
        """Records a provider event on its checkout; True when this status is new for it.

        `allow_prepared`: a confirmed fact may pay a checkout whose link was never made (the
        standalone ports); `on_state(session, account, order, checkout, old_state)` runs in this
        transaction when the event moves the checkout to another state.
        """
        context = self.context(provider)
        with self.db.transaction() as session:
            # Lock the owning account first, matching Billing and native identity operations.
            hint = session.scalar(
                select(Checkout).where(
                    Checkout.provider == provider, Checkout.external_id == event.external_id
                )
            )
            identifier = event.order_id or (hint.id if hint else None)
            order = session.get(Order, identifier) if identifier else None
            if not order:
                raise PaymentError("Unknown checkout")
            self.commerce._lock_accounts_in(session, [order.account_id])
            checkout = session.scalar(
                select(Checkout).where(Checkout.id == identifier).with_for_update()
            )
            if checkout is None:
                raise PaymentError("Unknown checkout")
            order = session.scalar(select(Order).where(Order.id == identifier).with_for_update())
            is_stars = provider == "telegram_stars"
            account = session.get(Account, order.account_id)
            if is_stars:
                valid_provider_amount = (
                    account is not None
                    and checkout.provider_amount == event.amount_minor
                    and checkout.provider_currency == event.currency == "XTR"
                    and str(account.telegram_id) == str(event.telegram_user_id)
                )
            else:
                valid_provider_amount = (
                    checkout.amount_minor == event.amount_minor
                    and checkout.currency == event.currency
                )
            valid_external_id = checkout.external_id in {None, event.external_id} or (
                is_stars and checkout.external_id.startswith("stars-invoice-")
            )
            if (
                checkout is None
                or checkout.provider != provider
                or checkout.context != context
                or not valid_external_id
                or not valid_provider_amount
                or minor(order.amount) != checkout.amount_minor
                or order.currency != checkout.currency
                or (checkout.state == "prepared" and not allow_prepared)
            ):
                raise PaymentError("Payment facts do not match the checkout")
            old_state = checkout.state
            checkout.external_id = event.external_id
            new_event = not session.scalar(
                select(CheckoutEvent.id).where(
                    CheckoutEvent.checkout_id == identifier, CheckoutEvent.status == event.status
                )
            )
            if new_event:
                session.add(CheckoutEvent(checkout_id=identifier, status=event.status))
            if event.status in {"refund", "refunded", "chargeback", "review", "locked"}:
                checkout.review, checkout.last_error = True, "provider_review_required"
                if checkout.state != "fulfilled":
                    checkout.state = "manual_review"
                if new_event:
                    session.add(
                        Audit(
                            action="payment_review",
                            target=identifier,
                            reason="Сообщение провайдера требует проверки.",
                            details={"provider": provider, "status": event.status},
                        )
                    )
                if order.subscription_id:
                    key = "dispute:" + order.subscription_id
                    row = session.get(Setting, key)
                    value = {"enabled": True, "checkout_id": identifier, "reason": event.status}
                    if row:
                        row.value = value
                    else:
                        session.add(Setting(key=key, value=value))
                # A topup is never fulfilled as an order; its status is the balance's (row 2.6).
                if order.fulfilled_at is None and order.kind != "topup":
                    order.status = "reconciliation_required"
            elif event.status == "paid" and checkout.state not in PAID and not checkout.review:
                checkout.state, checkout.next_attempt = "paid", now()
            elif (
                event.status in {"canceled", "expired", "failed"}
                and checkout.state not in PAID
                and not checkout.review
            ):
                checkout.state = event.status
            checkout.provider_status = event.status
            if on_state is not None and checkout.state != old_state:
                on_state(session, account, order, checkout, old_state)
            return new_event

    def fulfill(self, identifier):
        with self.db.transaction() as session:
            checkout = session.get(Checkout, identifier)
            if checkout.review or checkout.state not in {"paid", "provisioning"}:
                return
            if checkout.context != self.context(checkout.provider):
                checkout.review, checkout.state, checkout.last_error = (
                    True,
                    "manual_review",
                    "provider_context_changed",
                )
                return
            topup = session.get(Order, identifier).kind == "topup"
        if topup:
            # A main balance topup is credited, never applied as an order (row 2.6): also when
            # recovery, the old webhook or `accept_stars_payment` recorded it as paid.
            from shop_bot.standalone.balance import credit_paid_topup

            credit_paid_topup(self.db, self.commerce, identifier, now())
            return
        with self.db.transaction() as session:
            checkout = session.get(Checkout, identifier)
            provider, context = checkout.provider, checkout.context
            fact = VerifiedPayment(
                provider,
                checkout.external_id,
                context,
                self.environment,
                identifier,
                Decimal(checkout.amount_minor) / 100,
                checkout.currency,
                now(),
            )
        try:
            result = Billing(self.commerce, context, self.environment, provider=provider).accept(
                fact
            )
            with self.db.transaction() as session:
                checkout = session.scalar(
                    select(Checkout).where(Checkout.id == identifier).with_for_update()
                )
                if checkout.review:
                    return
                order = session.get(Order, identifier)
                if result["status"] == "reconciliation_required":
                    checkout.review, checkout.state = True, "manual_review"
                elif order.fulfilled_at is not None:
                    checkout.state = "provisioning"
                    subscription = session.get(Subscription, order.subscription_id)
                    job = session.scalar(select(Job).where(Job.key == "provision:" + order.id))
                    if subscription and job and job.state == "done":
                        checkout.state = "fulfilled"
                    elif job and job.state in {"review", "blocked", "failed"}:
                        checkout.state, checkout.review = "manual_review", True
                        checkout.last_error = "provisioning_review_required"
                checkout.attempts = 0
                checkout.next_attempt = now() + timedelta(seconds=30)
        except Exception as exc:
            self.defer(identifier, exc)

    def defer(self, identifier, error):
        with self.db.transaction() as session:
            checkout = session.scalar(
                select(Checkout).where(Checkout.id == identifier).with_for_update()
            )
            checkout.attempts += 1
            checkout.last_error = type(error).__name__
            checkout.next_attempt = now() + timedelta(
                seconds=min(3600, 60 * 2 ** min(checkout.attempts, 6))
            )
            if checkout.attempts >= 24:
                checkout.state, checkout.review = "manual_review", True
        log.warning(
            "operation=payment_recovery checkout_id=%s error_type=%s",
            identifier,
            type(error).__name__,
        )

    def recover(self, limit=3):
        with ThreadPoolExecutor(max_workers=len(PROVIDERS)) as pool:
            futures = [
                pool.submit(self._recover_provider, provider, limit) for provider in PROVIDERS
            ]
            for future in futures:
                future.result()

    def _recover_provider(self, provider, limit):
        if provider in PROVIDERS:
            with self.db.transaction() as session:
                identifiers = list(
                    session.scalars(
                        select(Checkout.id)
                        .where(
                            Checkout.provider == provider,
                            Checkout.next_attempt <= now(),
                            Checkout.state.not_in(TERMINAL),
                            Checkout.review.is_(False),
                        )
                        .order_by(Checkout.next_attempt)
                        .limit(limit)
                    )
                )
            for identifier in identifiers:
                # Session advisory lock survives commits and covers this single recovery operation.
                with self.db.engine.connect() as connection:
                    acquired = connection.scalar(
                        text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"),
                        {"key": "payment:" + identifier},
                    )
                    connection.commit()
                    if not acquired:
                        continue
                    try:
                        self._recover_one(identifier)
                    except Exception as exc:
                        self.defer(identifier, exc)
                    finally:
                        connection.execute(
                            text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"),
                            {"key": "payment:" + identifier},
                        )
                        connection.commit()

    def _recover_one(self, identifier):
        with self.db.transaction() as session:
            checkout = session.get(Checkout, identifier)
            state = checkout.state
            wire = self._wire_in(session, checkout)
            if checkout.context != self.context(checkout.provider):
                raise PaymentError("Provider context changed")
            if (
                state in {"creating", "unknown"}
                and not checkout.external_id
                and checkout.provider not in {"heleket", "telegram_stars"}
            ):
                checkout.state, checkout.review, checkout.last_error = (
                    "manual_review",
                    True,
                    "external_identity_unknown",
                )
                return
            if state == "prepared":
                # A crash before the claimed network attempt is the only safe create retry.
                pass
        if state == "prepared":
            self.create(identifier)
        elif state in {"paid", "provisioning"}:
            self.fulfill(identifier)
        else:
            provider = wire["provider"]
            event, invoice = asyncio.run(
                PROVIDERS[provider].get_payment(wire, **self.options(provider))
            )
            if event is not None:
                self.apply(wire["provider"], event)
            if invoice:
                self.attach(identifier, invoice)
            with self.db.transaction() as session:
                checkout = session.scalar(
                    select(Checkout).where(Checkout.id == identifier).with_for_update()
                )
                checkout.attempts += 1
                checkout.next_attempt = now() + timedelta(
                    seconds=min(3600, 60 * 2 ** min(checkout.attempts, 6))
                )
                if checkout.attempts >= 24 and checkout.state not in PAID:
                    checkout.state, checkout.review = "manual_review", True
