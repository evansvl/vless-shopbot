"""Standalone `Payments` and `MerchantGateway` (plan 3.3, row 2.3; spec 4.5).

The ports drive the commerce engine of `vless_shopbot_infrastructure`, the storage of the running bot:

- a payment is an engine order (`v5_orders`) with its provider checkout (`shop_checkouts`); the
  order id is the payment id and the stars `invoice_payload`. `quote_id` is a `v5_quotes` row of
  the standalone `Catalog.quote` (row 2.2), `customer_id` a `v5_accounts` id;
- `open` places the order with the engine's `create_order`, which keeps its checks (consent,
  quote and subscription versions, bonus and promo reservation) and its idempotency by
  (account, `request_key`). Ban, open sales and consent are `subscriptions.check_can_buy_in`
  (row 2.2). A pending invoice younger than 15 minutes for the same order inputs, method and
  merchant keys is given again; its own bonus reserve counts as available (spec 4.5);
- `settle` records the fact on the checkout (`port.payments.Payments.apply`: one new `paid`
  event under the checkout lock decides `repeated`) and fulfils the order at once
  (`Payments.fulfill` → `Billing.accept`), which creates or extends the subscription exactly
  once. Once the fact is recorded, a failure to fulfil now gives `pending`, never an error: the
  old recovery loop retries, an order the engine sends to reconciliation waits for the owner.
  A second stars charge of one invoice is recorded as its own `v5_payments` row for the owner
  (audit and the operations queue); it is never answered as a repeat;
- a cancelled or failed invoice gives its bonus, credit and promo reserve back; a late success
  takes it again (`money.bonuses.on_transition`: `spend_release`, `spend_late`);
- provider keys are a parameter: this installation's `site:*` rows with the environment of `ctx`
  winning (plan 2.4), never the process-wide settings;
- stars: the core sends the invoice itself (plan 3.2). A stars checkout is opened as `pending`
  with its amount in stars, and the transport has `stars_invoices=False`, so the old `create`
  and `recover` never send one for it;
- the main balance (row 2.6, `balance.py`): a topup is an order of kind topup with its checkout,
  credited in the transaction that records its payment (`_on_state`) and never applied as an
  order; after a settlement its «top up and pay» runs (`Balance.run_then_pay`). An order paid
  from the balance is placed by `create_order` with a `BalanceOpening`: no checkout, charged and
  applied in the same transaction. With the balance on, `open` refuses orders (`balance_only`).

The engine options (runtime policy, panel, settings) are those of `ctx.extra["store.commerce"]`,
the engine the store shares. Referral rewards of orders are paid by the engine's fulfilment
(`referrals.accrue_order_in`); `provider_event` reverses and restores them (row 2.6). Not here
yet: the payer of a payment as a column (`payer_tg_user_id`, stage 6).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Any, TypeVar

from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import object_session

from shop_bot.integrations.payments import CHECKOUT_PROVIDERS, PROVIDERS, WEBHOOK_PROVIDERS
from shop_bot.integrations.payments.common import (
    PaymentError,
    PaymentEvent,
    PaymentRejected,
    PaymentUnavailable,
    minor,
)
from shop_bot.integrations.payments.config import build
from shop_bot.port.commerce import Commerce as PortCommerce
from shop_bot.port.configuration import Configuration
from shop_bot.port.models import Checkout, CheckoutEvent
from shop_bot.port.payments import PAID, release_reserve_in
from shop_bot.port.payments import Payments as Transport
from vless_shopbot_core.consent import NO_DOCUMENTS
from vless_shopbot_core.errors import (
    Conflict,
    DomainError,
    Forbidden,
    InvalidInput,
    NotFound,
    SalesClosed,
    Stale,
    TemporaryFailure,
    TermsRequired,
)
from vless_shopbot_core.models import (
    CheckStatus,
    InvoiceState,
    LegalEdition,
    MerchantMethod,
    MessageRef,
    Payment,
    PaymentCheck,
    PaymentFact,
    PaymentRequest,
    PaymentStatus,
    SalesStatus,
    Settlement,
    ShopScope,
)
from vless_shopbot_core.money.balance import stars_for_kop
from vless_shopbot_core.money.review import ManualReview
from vless_shopbot_core.money.stars import INVOICE_CLAIM_TTL, check_invoice_stars
from vless_shopbot_core.operations import OperationRecord
from vless_shopbot_infrastructure.billing import Billing
from vless_shopbot_infrastructure.commerce import Commerce as Engine
from vless_shopbot_infrastructure.commerce import validate_payment_methods
from vless_shopbot_infrastructure.db import Account, Audit, Job, Order, PromoUse, Quote, Setting
from vless_shopbot_infrastructure.db import Payment as PaymentRecord
from vless_shopbot_infrastructure.db import uid as _uid

from .context import StandaloneContext
from .store.common import on_the_shop_clock

__all__ = [
    "BalanceOpening",
    "PaymentsEngine",
    "StandalonePayments",
    "configured",
    "make",
    "opening_balance",
    "provider_keys",
]

log = logging.getLogger(__name__)
T = TypeVar("T")

STARS = "telegram_stars"
INVOICE_CLAIMED = "stars_invoice_claimed"
"""`shop_checkout_events` status of a stars invoice being sent; `received_at` is the claim."""
INVOICE_SENT = "stars_invoice_sent"
"""`shop_checkout_events` status of a stars invoice Telegram took: never claimed again."""
MERCHANT_PROVIDERS = tuple(name for name in CHECKOUT_PROVIDERS if name != STARS)
"""Providers of a link payment, in the order `methods` lists them; a method id is a provider."""

STARS_TTL = timedelta(minutes=60)
REUSE_WINDOW = timedelta(minutes=15)
OPEN_STATES = ("prepared", "creating", "pending", "unknown")
"""Checkout states of an invoice nobody has cancelled or paid yet."""
FAILED_STATES = ("invoice_failed", "failed")
REVIEW_STATES = ("reconciliation_required", "refund_review")
"""Engine order states that wait for the owner; an unpaid one is never paid by its link."""
PROVISION_REVIEW = ("review", "blocked", "failed")
"""States of a `provision:<order>` job that stopped for the owner (`Payments.fulfill`)."""


SNAPSHOT_KEY = "standalone_payment"
"""Key in the order's quote snapshot that keeps what the `payments` row of spec 3.3 would:
the terms edition of the invoice (`offer_document_id`)."""

KEY_NAMES = (
    "platega_merchant_id",
    "platega_secret",
    "platega_base_url",
    "cryptobot_token",
    "cryptobot_environment",
    "heleket_merchant_id",
    "heleket_api_key",
    "telegram_bot_token",
)
"""Provider settings, stored as `site:<name>` and overridden by the env variable `<NAME>`."""

ENGINE_OPTIONS = (
    "local_test",
    "accounts",
    "notification_dir",
    "notification_allowlist",
    "panel_provider",
    "mail_transport",
    "device_bindings",
    "referral_bot_url",
    "telegram_notification_allowlist",
    "sandbox_payments",
    "owner_id",
    "public_settings",
    "connection_provider",
    "runtime_policy",
)
"""`Commerce.__init__` options, copied from the engine the store shares."""

KINDS = {"purchase": "purchase", "renew": "renewal", "upgrade": "upgrade", "devices": "devices"}
QUOTE_KINDS = KINDS | {"downgrade": "downgrade", "topup": "topup"}
CHECK_STATES: dict[str, CheckStatus] = {
    "canceled": "cancelled",
    "expired": "expired",
    "failed": "failed",
    "invoice_failed": "failed",
}
CLOSED = {
    "maintenance": "maintenance",
    "legal_not_configured": "no_documents",
    "payment_method_unavailable": "no_merchant",
}
DB_ERRORS = (OperationalError, DBAPIError)


def provider_keys(ctx: StandaloneContext) -> dict[str, str]:
    """Provider keys of this installation: its `site:*` rows, the env of `ctx` wins (plan 2.4)."""
    stored = Configuration(ctx.db).all()
    keys = {name: stored[name] for name in KEY_NAMES if stored.get(name)}
    for name in KEY_NAMES:
        if value := ctx.env.get(name.upper()):
            keys[name] = value
    return keys


def configured(provider: str, keys: Mapping[str, str]) -> bool:
    """Whether the keys of a provider pass its config model."""
    try:
        build(PROVIDERS[provider].Config, keys)
    except ValueError:
        return False
    return True


def provider_context(provider: str, keys: Mapping[str, str]) -> str:
    """The keys' fingerprint the old transport compares; never shows the keys in errors."""
    try:
        return build(PROVIDERS[provider].Config, keys).context()
    except ValidationError:
        raise Conflict("Ключи платёжной системы не настроены.", "provider_keys_invalid") from None


@dataclass(frozen=True)
class _MethodFacts:
    """What decides the link methods on offer."""

    keys: Mapping[str, str]
    minimum: int
    accepted: frozenset[str] | None  # enabled in the engine's `payment_methods`; None: any


@dataclass(frozen=True)
class _Opening:
    """What `open` decided before the engine places the order."""

    provider: str
    context: str
    terms: LegalEdition | None
    at: datetime
    stars_rate: Decimal | None


@dataclass
class BalanceOpening:
    """`Balance.pay` placing an order paid from the main balance (row 2.6).

    `create_order` makes no checkout for it (`placing` is the new order) and the order is
    charged and applied by `balance.charge_in` before `create_order`'s transaction ends.
    """

    at: datetime
    quote_id: str
    total_kop: int
    bonus_kop: int
    bonus_cap: Decimal
    paying_topup_id: str | None = None
    # The current terms edition when the order is placed, as `open` keeps it (spec 3.3, 8.6).
    terms: LegalEdition | None = None
    placing: str | None = None
    charged: bool = False


_OPENING: ContextVar[_Opening | BalanceOpening | None] = ContextVar(
    "standalone_payment_opening", default=None
)


@contextmanager
def opening_balance(opening: BalanceOpening) -> Iterator[BalanceOpening]:
    """`create_order` calls inside place an order paid from the balance."""
    token = _OPENING.set(opening)
    try:
        yield opening
    finally:
        _OPENING.reset(token)


class _Reused(Exception):
    """The engine found a pending invoice to give again; the new order is rolled back."""

    def __init__(self, order_id: str):
        super().__init__(order_id)
        self.order_id = order_id


class PaymentsEngine(PortCommerce):
    """The engine as the ports place orders: no old invoice transport, checkouts of `open`."""

    # The old bot's `create_order` also sends the invoice; the ports ask for a link separately.
    create_order = Engine.create_order

    def _pays_without_method(self, quote) -> bool:
        """An order paid from the balance needs no provider method, also on a live engine."""
        return isinstance(_OPENING.get(), BalanceOpening)

    def prepare_checkout_in(self, session, order, quote) -> None:
        """The checkout of a new order with a price, inside `create_order`'s transaction."""
        opening = _OPENING.get()
        if isinstance(opening, BalanceOpening):
            # No checkout: `_order_dto` charges it, after `create_order` reserved the promo code.
            opening.placing = order.id
            return
        if opening is None:  # only `open` and `Balance.pay` place an order with a price
            raise DomainError("payment_method_required", "Выберите способ оплаты.", 409)
        bound = (quote.snapshot.get("payment_method") or {}).get("id")
        if bound is not None and bound != opening.provider:
            raise Stale("Способ оплаты изменился. Обновите расчёт.", "quote_stale")
        amount = minor(order.amount)
        stars = opening.provider == STARS
        provider_amount = None
        if stars:
            if order.currency != "RUB" or opening.stars_rate is None:
                raise InvalidInput("Звёздами этот заказ не оплатить.", "stars_unavailable")
            provider_amount = stars_for_kop(amount, opening.stars_rate)
            # Telegram refuses a larger invoice; raised here, the new order is rolled back.
            check_invoice_stars(provider_amount)
        # Under the account lock of `create_order`; the new order's reserve is already counted.
        account = session.get(Account, order.account_id)
        available = _available(account) + _money(quote.snapshot, "bonus_amount")
        reused = reusable_in(session, account, quote.snapshot, opening, available, order.id)
        if reused is not None:
            raise _Reused(reused)
        order.created_at = opening.at
        session.add(
            Checkout(
                id=order.id,
                provider=opening.provider,
                context=opening.context,
                amount_minor=amount,
                currency=order.currency,
                provider_amount=provider_amount,
                provider_currency="XTR" if stars else None,
                # Stars: the core sends the invoice; a link: `request_invoice` makes it.
                state="pending" if stars else "prepared",
                next_attempt=opening.at + timedelta(minutes=2),
                created_at=opening.at,
            )
        )
        save_terms(quote, opening.terms)
        session.flush()

    def _order_dto(self, o):
        """`create_order` ends here, inside its transaction: an order of `Balance.pay` is
        charged and applied now, after its bonus and promo code are reserved (row 2.6)."""
        opening = _OPENING.get()
        if isinstance(opening, BalanceOpening) and opening.placing == o.id and not opening.charged:
            from .balance import charge_in

            charge_in(self, object_session(o), o, opening)
        return super()._order_dto(o)


def reusable_in(
    session,
    account: Account,
    snapshot: Mapping[str, Any],
    opening: _Opening,
    available_bonus: Decimal,
    exclude: str | None = None,
) -> str | None:
    """A pending invoice to give again (spec 4.5): younger than 15 minutes, the same order
    inputs, method and merchant keys, and a link that can still be made or paid.

    The invoice's own reserve counts as the customer's: a new quote that used all the bonuses
    left (`available_bonus`) matches an invoice that reserved more for the same order, and a new
    quote without the remembered promo code (the invoice holds it) matches the invoice with it.
    """
    query = (
        select(Order.id, Quote.snapshot, Checkout.state, Checkout.external_id)
        .join(Quote, Quote.id == Order.quote_id)
        .join(Checkout, Checkout.id == Order.id)
        .where(
            Order.account_id == account.id,
            Order.status == "awaiting_payment",
            Order.created_at > opening.at - REUSE_WINDOW,
            Checkout.provider == opening.provider,
            Checkout.context == opening.context,
            Checkout.state.in_(OPEN_STATES),
            Checkout.review.is_(False),
        )
        .order_by(Order.created_at.desc())
    )
    if exclude is not None:
        query = query.where(Order.id != exclude)
    wanted, bonus = _inputs(snapshot), _money(snapshot, "bonus_amount")
    promo, remembered = snapshot.get("promo_code"), (account.pending_promo or {}).get("code")
    for order_id, old, state, external in session.execute(query).all():
        if state in ("creating", "unknown") and external is None:
            continue  # its link may never come: `request_invoice` answers failed
        if _inputs(old) != wanted:
            continue
        held = old.get("promo_code")
        if held != promo:
            use = session.get(PromoUse, order_id)
            own_promo = (
                promo is None and held == remembered and use is not None and use.state == "reserved"
            )
            if not own_promo:
                continue
        elif _price(old) != _price(snapshot):
            continue
        reserved = _money(old, "bonus_amount")
        if bonus == reserved or (bonus < reserved and bonus == available_bonus):
            return order_id
    return None


def _inputs(snapshot: Mapping[str, Any]) -> tuple:
    """The order inputs a quote was made from, before discounts and bonuses."""
    devices = snapshot.get("device_pricing") or {}
    return (
        snapshot.get("action"),
        snapshot.get("product_id"),
        (snapshot.get("basis") or {}).get("period_days"),
        snapshot.get("subscription_id"),
        snapshot.get("devices_limit"),
        devices.get("extra_devices"),
        snapshot.get("credit_amount"),
        _money(snapshot, "base_amount"),
        _money(snapshot, "device_amount"),
        snapshot.get("currency"),
    )


def _price(snapshot: Mapping[str, Any]) -> Decimal:
    """The order's price before bonuses."""
    return _money(snapshot, "total") + _money(snapshot, "bonus_amount")


def _money(snapshot: Mapping[str, Any], name: str) -> Decimal:
    return Decimal(str(snapshot.get(name) or "0"))


def _available(account: Account) -> Decimal:
    """Bonuses not reserved by other invoices, as `quote_with_max_bonus` counts them."""
    free = (account.bonus_balance or 0) - (account.bonus_reserved or 0)
    return max(Decimal(0), Decimal(free)).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)


class StandalonePayments:
    """`Payments` and `MerchantGateway` of one standalone installation.

    Besides the ports it has `webhook` and `cancel`, for the provider routes and the expiry of
    invoices; the core never calls them.
    """

    def __init__(self, ctx: StandaloneContext):
        self.ctx = ctx

    # --- Payments ----------------------------------------------------------------------------

    async def open(self, s: ShopScope, customer_id: str, request: PaymentRequest) -> Payment:
        """An invoice for the customer's quote; one order per `request_key` (spec 4.5)."""
        self._own(s)
        known = await self._run(self._by_key, customer_id, request.request_key, request.quote_id)
        if known is not None:
            return known
        loaded = (await self.ctx.settings()).settings
        if loaded.balance.enabled:
            raise Conflict("Заказ оплачивается с баланса.", "balance_only")
        sales: SalesStatus = await self.ctx.port("storefront").status(s)
        facts = await self._run(self._method_facts)
        keys = facts.keys
        # A quote of a live engine is bound to the method it was priced for (row 2.2).
        bound = await self._run(self._bound, customer_id, request.quote_id)
        if request.method == "stars":
            payments = loaded.payments
            if not (payments.stars_enabled and payments.stars_rate and sales.stars_ok):
                raise InvalidInput("Звёздами этот заказ не оплатить.", "stars_unavailable")
            if not configured(STARS, keys):
                raise InvalidInput("Звёздами этот заказ не оплатить.", "stars_unavailable")
            provider = STARS
        else:
            if not sales.merchant_ok:
                raise SalesClosed(sales.reasons or ("no_merchant",))
            wanted = request.merchant_method or (bound if bound in MERCHANT_PROVIDERS else None)
            provider = self._merchant(wanted, loaded, facts)
        if bound is not None and bound != provider:
            raise Stale("Способ оплаты изменился. Обновите расчёт.", "quote_stale")
        context = provider_context(provider, keys)
        return await self._run(
            self._open, customer_id, request, provider, context, loaded.payments.stars_rate, sales
        )

    async def redeem(
        self, s: ShopScope, customer_id: str, quote_id: str, request_key: str
    ) -> Settlement:
        """An order without an invoice: total 0 (bonuses) or a downgrade; else `Conflict`."""
        self._own(s)
        sales: SalesStatus = await self.ctx.port("storefront").status(s)
        return await self._run(self._redeem, customer_id, quote_id, request_key, sales)

    async def for_payer(self, s: ShopScope, payment_id: str, payer_tg_id: int) -> Payment | None:
        """The payment of this payer from the database only, for `pre_checkout_query`."""
        if s != self.ctx.scope:
            return None
        return await self._run(self._for_payer, payment_id, payer_tg_id)

    async def settle(self, s: ShopScope, payment_id: str, fact: PaymentFact) -> Settlement:
        """Records a confirmed payment and fulfils its order exactly once (spec 4.5).

        A topup is credited instead, and its «top up and pay» runs after (spec 4.13).
        """
        self._own(s)
        settlement = await self._settling(self._settle, payment_id, fact)
        await self._then_pay(s, settlement)
        return settlement

    async def mark_refunded(self, s: ShopScope, payment_id: str, tg_charge_id: str) -> Payment:
        """`refunded_payment` of stars: recorded once by `Billing.refund`, the term stays.

        A stars topup is reversed as a provider refund of its whole credit (spec 4.13).
        """
        self._own(s)
        topup = await self._run(self._stars_topup, payment_id, tg_charge_id)
        if topup is not None:
            await self.ctx.port("balance").provider_event(
                s, payment_id, "refund", tg_charge_id, topup
            )
            return await self._run(self._payment, payment_id)
        return await self._run(self._mark_refunded, payment_id, tg_charge_id)

    async def claim_stars_invoice(self, s: ShopScope, payment_id: str) -> bool:
        """The first claim of the stars invoice wins, a stale one is taken again (spec 4.5)."""
        self._own(s)
        return await self._run(self._claim_invoice, payment_id)

    async def stars_invoice_sent(self, s: ShopScope, payment_id: str) -> None:
        """Telegram took the invoice: the claim is final (spec 4.5)."""
        self._own(s)
        await self._run(self._invoice_sent, payment_id)

    async def release_stars_invoice(self, s: ShopScope, payment_id: str) -> None:
        """The invoice did not go out: the claim is removed, so a repeat sends it (spec 4.5)."""
        self._own(s)
        await self._run(self._release_invoice, payment_id)

    def _claim_invoice(self, payment_id: str) -> bool:
        with self.ctx.transaction() as session:
            self._order_in(session, payment_id)
            self._locked_checkout(session, payment_id)  # claims of one payment in turn
            events = {
                event.status: event
                for event in session.scalars(
                    select(CheckoutEvent).where(
                        CheckoutEvent.checkout_id == payment_id,
                        CheckoutEvent.status.in_([INVOICE_CLAIMED, INVOICE_SENT]),
                    )
                )
            }
            moment = self.ctx.clock.now()
            claim = events.get(INVOICE_CLAIMED)
            if INVOICE_SENT in events or (
                claim is not None and moment - claim.received_at < INVOICE_CLAIM_TTL
            ):
                return False
            if claim is not None:
                claim.received_at = moment
            else:
                session.add(
                    CheckoutEvent(
                        id=_uid(),
                        checkout_id=payment_id,
                        status=INVOICE_CLAIMED,
                        received_at=moment,
                    )
                )
            return True

    def _invoice_sent(self, payment_id: str) -> None:
        with self.ctx.transaction() as session:
            self._order_in(session, payment_id)
            session.execute(
                insert(CheckoutEvent)
                .values(id=_uid(), checkout_id=payment_id, status=INVOICE_SENT)
                .on_conflict_do_nothing(index_elements=["checkout_id", "status"])
            )

    def _release_invoice(self, payment_id: str) -> None:
        with self.ctx.transaction() as session:
            self._order_in(session, payment_id)
            session.execute(
                delete(CheckoutEvent).where(
                    CheckoutEvent.checkout_id == payment_id,
                    CheckoutEvent.status == INVOICE_CLAIMED,
                )
            )

    # --- MerchantGateway ---------------------------------------------------------------------

    async def methods(self, s: ShopScope) -> list[MerchantMethod]:
        """Configured link providers that `payments.methods` does not switch off."""
        self._own(s)
        loaded = (await self.ctx.settings()).settings
        return self._methods(loaded, await self._run(self._method_facts))

    async def request_invoice(
        self, s: ShopScope, payment_id: str, notice: MessageRef
    ) -> InvoiceState:
        """Creates the provider link at once; a repeat gives the same link (plan 3.3)."""
        self._own(s)
        return await self._run(self._request_invoice, payment_id)

    async def request_check(self, s: ShopScope, payment_id: str) -> PaymentCheck:
        """«Проверить оплату»: asks the provider now and settles a paid invoice (spec 4.5)."""
        self._own(s)
        check = await self._settling(self._request_check, payment_id)
        await self._then_pay(s, check.settlement)
        return check

    # --- not ports ---------------------------------------------------------------------------

    async def webhook(
        self,
        s: ShopScope,
        provider: str,
        data: Mapping[str, Any],
        raw: bytes,
        headers: Mapping[str, str],
    ) -> Settlement | None:
        """A provider webhook checked with this installation's keys; a paid event is settled.

        A bad signature or facts that do not match the invoice raise `Forbidden`; events other
        than paid only change the checkout and give None.
        """
        self._own(s)
        if provider not in WEBHOOK_PROVIDERS:
            raise NotFound("Провайдер не найден.")
        settlement = await self._settling(self._webhook, provider, data, raw, headers)
        await self._then_pay(s, settlement)
        return settlement

    async def provider_event(
        self, s: ShopScope, payment_id: str, kind: str, ref: str, amount_kop: int
    ) -> ManualReview | None:
        """A provider refund, dispute or won dispute of a link payment (spec 4.5, 4.13, 4.14).

        For the provider routes once a provider reports refund ids and amounts; the core never
        calls it. A topup goes to `Balance.provider_event`; an order writes the event row and
        reverses its referral rewards in proportion, a won dispute restores them. A dispute
        after a won one goes to the operations queue.
        """
        self._own(s)
        if kind not in ("refund", "dispute", "dispute_won"):
            raise ValueError(f"unknown provider event {kind!r}")
        if await self._run(self._is_topup, payment_id):
            return await self.ctx.port("balance").provider_event(
                s, payment_id, kind, ref, amount_kop
            )
        return await self._run(self._order_event, payment_id, kind, ref, amount_kop)

    async def cancel(self, s: ShopScope, payment_id: str) -> None:
        """The system cancels a pending invoice and gives its reserve back; a later confirmed
        payment still settles it and takes the reserve again."""
        self._own(s)
        await self._run(self._cancel, payment_id)

    async def _settling(self, fn: Callable[..., T], *args: Any) -> T:
        """`_run` with the shop settings a topup credit needs inside the transport (row 2.6)."""
        from .balance import SETTINGS

        token = SETTINGS.set((await self.ctx.settings()).settings)
        try:
            return await self._run(fn, *args)
        finally:
            SETTINGS.reset(token)

    async def _then_pay(self, s: ShopScope, settlement: Settlement | None) -> None:
        """«Top up and pay» of a settled topup, once; nothing for other payments (spec 4.13)."""
        if settlement is not None and settlement.kind == "topup" and settlement.payment_id:
            await self.ctx.port("balance").run_then_pay(s, settlement.payment_id)

    # --- the engine and the transport ----------------------------------------------------------

    def engine(self) -> PaymentsEngine:
        """`PaymentsEngine` with the options of the engine the store shares."""
        engine = self.ctx.extra.get("payments.engine")
        if engine is None:
            shared = self.ctx.extra.get("store.commerce")
            options = {} if shared is None else {n: getattr(shared, n) for n in ENGINE_OPTIONS}
            engine = self.ctx.extra.setdefault(
                "payments.engine", PaymentsEngine(self.ctx.db, **options)
            )
        return engine

    def environment(self) -> str:
        """`environment` of the engine's orders, as `create_order` names it."""
        engine = self.engine()
        if engine.scoped_payments:
            return "scoped_live"
        if engine.live:
            return "live"
        return "local_test" if engine.local_test and not engine.sandbox_payments else "sandbox"

    def transport(self) -> Transport:
        """The old checkout transport with this installation's keys, transport and environment."""
        return Transport(
            self.engine(),
            keys=provider_keys(self.ctx),
            transport=self.ctx.provider_transport,
            environment=self.environment(),
            stars_invoices=False,
            return_url=self.ctx.env.get("APPLICATION_URL"),
        )

    # --- placing orders (worker thread) ------------------------------------------------------

    def _by_key(self, customer_id: str, request_key: str, quote_id: str) -> Payment | None:
        with self.ctx.transaction() as session:
            account = self._account(session, customer_id)
            order = session.scalar(
                select(Order).where(
                    Order.account_id == account.id, Order.idempotency_key == request_key
                )
            )
            if order is None:
                return None
            if order.quote_id != quote_id:
                raise Conflict("Ключ операции уже использован.", "key_conflict")
            return self._payment_in(session, order)

    def _open(
        self,
        customer_id: str,
        request: PaymentRequest,
        provider: str,
        context: str,
        stars_rate: Decimal | None,
        sales: SalesStatus,
    ) -> Payment:
        now = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            account = self._account(session, customer_id, lock=True)
            quote = self._quote_in(session, account, request.quote_id, now)
            snapshot = quote.snapshot
            if snapshot.get("action") == "downgrade" or _money(snapshot, "total") <= 0:
                raise Conflict("Этот заказ не требует оплаты.", "nothing_to_pay")
            self.ctx.port("subscriptions").check_can_buy_in(
                session, account, sales, new=snapshot.get("action") == "purchase"
            )
            # Without its own documents the installation sells as before, with no terms edition
            # on the payment (owner, 1.12.2026); hosted always has documents.
            documents = self.ctx.port("legal").current_in(session)
            terms = documents.terms if documents is not None else None
            opening = _Opening(provider, context, terms, now, stars_rate)
            # Before `create_order`: its bonus and promo checks do not count an invoice's own
            # reserve, so a repeat with bonuses or a promo code would be refused there.
            reused = reusable_in(session, account, snapshot, opening, _available(account))
            if reused is not None:
                return self._payment_in(session, session.get(Order, reused))
            account_id = account.id
        token = _OPENING.set(opening)
        try:
            order_id = self.engine().create_order(
                account_id, request.quote_id, request.request_key, source="bot"
            )["id"]
        except _Reused as reused:
            order_id = reused.order_id
        finally:
            _OPENING.reset(token)
        with self.ctx.transaction() as session:
            return self._payment_in(session, session.get(Order, order_id))

    def _redeem(
        self, customer_id: str, quote_id: str, request_key: str, sales: SalesStatus
    ) -> Settlement:
        """An order with a total of 0 (bonuses, a downgrade) placed and applied by the engine;
        idempotent by (account, `request_key`) as `create_order` is."""
        with self.ctx.transaction() as session:
            account = self._account(session, customer_id, lock=True)
            placed = session.scalar(
                select(Order).where(
                    Order.account_id == account.id, Order.idempotency_key == request_key
                )
            )
            if placed is None:
                quote = self._quote_in(session, account, quote_id, self.ctx.clock.now())
                if _money(quote.snapshot, "total") != 0:
                    raise Conflict("Заказ нужно оплатить.", "payment_required")
                self.ctx.port("subscriptions").check_can_buy_in(
                    session, account, sales, new=quote.snapshot.get("action") == "purchase"
                )
                # The edition the order is placed under, as `open` and a balance payment keep it
                # (spec 3.3, 8.6). One quote gives one order: `create_order` returns the placed
                # one for a new key too, and its edition must stay.
                if session.scalar(select(Order.id).where(Order.quote_id == quote.id)) is None:
                    documents = self.ctx.port("legal").current_in(session)
                    save_terms(quote, documents.terms if documents is not None else None)
            account_id = account.id
        order = self.engine().create_order(account_id, quote_id, request_key, source="bot")
        return self._settlement(order["id"])

    # --- recording payments (worker thread) --------------------------------------------------

    def _settle(self, payment_id: str, fact: PaymentFact) -> Settlement:
        transport = self.transport()
        with self.ctx.transaction() as session:
            order, checkout = self._order_in(session, payment_id)
            method = "stars" if checkout.provider == STARS else "merchant"
            if fact.source != method:
                raise Conflict("Способ оплаты не совпадает.", "method_mismatch")
            account = session.get(Account, order.account_id)
            event = _event(order, checkout, account, fact)
            other_charge = method == "stars" and _other(checkout.external_id, event.external_id)
            first = _First.of(order, session.get(Quote, order.quote_id))
        if other_charge:
            return self._second_charge(transport, payment_id, event, fact)
        if first.applied:
            return self._settlement(payment_id, repeated=True)  # idempotent by the payment id
        try:
            fresh = transport.apply(
                checkout.provider, event, allow_prepared=True, on_state=self._on_state
            )
        except PaymentError:
            if method == "stars" and self._other_charge(payment_id, event.external_id):
                # A concurrent first charge won the checkout: this one is a second charge.
                return self._second_charge(transport, payment_id, event, fact)
            raise Conflict("Оплата не совпадает со счётом.", "payment_mismatch") from None
        return self._fulfil(transport, payment_id, fresh, first)

    def _other_charge(self, payment_id: str, charge: str) -> bool:
        with self.ctx.transaction() as session:
            _, checkout = self._order_in(session, payment_id)
            return _other(checkout.external_id, charge)

    def _fulfil(self, transport: Transport, payment_id: str, fresh: bool, first: _First):
        """After the fact is committed: fulfil and read, but never fail the caller now.

        A database error here would make the repeat answer `repeated` and the core would never
        announce the payment; the answer is `pending` and the recovery loop finishes the work.
        A topup is never fulfilled as an order: one credited by the transport's hook is done, a
        paid one recorded without the hook is credited here (row 2.6).
        """
        try:
            if first.kind == "topup":
                from .balance import credit_paid_topup

                credit_paid_topup(self.ctx.db, self.engine(), payment_id, self.ctx.clock.now())
            else:
                transport.fulfill(payment_id)
            return self._settlement(payment_id, repeated=not fresh)
        except DB_ERRORS as error:
            log.warning(
                "operation=payment_fulfil payment_id=%s error_type=%s",
                payment_id,
                type(error).__name__,
            )
            return first.pending(not fresh)

    def _second_charge(
        self, transport: Transport, payment_id: str, event: PaymentEvent, fact: PaymentFact
    ):
        """Another stars charge for an invoice already paid: Telegram took the stars, so it is
        recorded as its own fact for the owner (spec 4.5) and never extends a second time.

        The first charge is fulfilled first: `Billing.accept` sends an order with two
        `v5_payments` rows to reconciliation. If it cannot be fulfilled now, the second charge
        waits outside `v5_payments`, in `v5_settings` (`stars-charge:*`), for the owner.
        """
        at = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            order = session.get(Order, payment_id)
            topup = order.kind == "topup"
            done = _First.of(order, session.get(Quote, order.quote_id)).applied
        if not done:
            try:
                if topup:
                    from .balance import credit_paid_topup

                    credit_paid_topup(self.ctx.db, self.engine(), payment_id, self.ctx.clock.now())
                else:
                    transport.fulfill(payment_id)
            except DB_ERRORS as error:
                log.warning(
                    "operation=payment_fulfil payment_id=%s error_type=%s",
                    payment_id,
                    type(error).__name__,
                )
        with self.ctx.transaction() as session:
            order, _ = self._order_in(session, payment_id)
            self.engine()._lock_accounts_in(session, [order.account_id])
            checkout = self._locked_checkout(session, order.id)
            session.refresh(order)
            quote = session.get(Quote, order.quote_id)
            kept = session.get(Setting, _charge_key(order.id, event.external_id))
            known = (
                kept is not None
                or session.scalar(
                    select(PaymentRecord.id).where(
                        PaymentRecord.provider == STARS,
                        PaymentRecord.terminal == checkout.context,
                        PaymentRecord.environment == order.environment,
                        PaymentRecord.provider_id == event.external_id,
                    )
                )
                is not None
            )
            # A topup is never a `v5_payments` row: that would end the customer's first purchase.
            if not known and (order.fulfilled_at is None or order.kind == "topup"):
                session.add(
                    Setting(
                        key=_charge_key(order.id, event.external_id),
                        value={
                            "order_id": order.id,
                            "charge": event.external_id,
                            "stars": fact.amount_stars,
                            "paid_at": fact.paid_at.isoformat(),
                            "refunded_at": None,
                        },
                    )
                )
            elif not known:
                session.add(
                    PaymentRecord(
                        provider=STARS,
                        provider_id=event.external_id,
                        terminal=checkout.context,
                        environment=order.environment,
                        order_id=order.id,
                        account_id=order.account_id,
                        original_account_id=order.account_id,
                        amount=order.amount,
                        currency=order.currency,
                        paid_at=fact.paid_at,
                        status="paid",
                    )
                )
            if not known:
                session.add(
                    Audit(
                        action="duplicate_stars_charge",
                        target=order.id,
                        reason="Второе списание звёзд за один счёт: проверьте и верните звёзды.",
                        details={"stars": fact.amount_stars, "first": checkout.external_id},
                    )
                )
                _queue(session, order.id, event.external_id, fact.amount_stars, at)
            return _First.of(order, quote).pending(repeated=known)

    def _webhook(
        self, provider: str, data: Mapping[str, Any], raw: bytes, headers: Mapping[str, str]
    ) -> Settlement | None:
        transport = self.transport()
        lowered = {key.lower(): value for key, value in headers.items()}
        try:
            options = transport.options(provider, network=False)
            event = PROVIDERS[provider].webhook(data, raw, lowered, **options)
            if event is None:
                return None
            fresh = transport.apply(provider, event, on_state=self._on_state)
        except (PaymentError, KeyError, TypeError, ValueError) as error:
            log.warning(
                "operation=payment_webhook provider=%s error_type=%s",
                provider,
                type(error).__name__,
            )
            raise Forbidden("Уведомление провайдера не принято.", "webhook_rejected") from None
        if event.status != "paid":
            return None
        with self.ctx.transaction() as session:
            order_id = event.order_id or session.scalar(
                select(Checkout.id).where(
                    Checkout.provider == provider, Checkout.external_id == event.external_id
                )
            )
            order = session.get(Order, order_id)
            first = _First.of(order, session.get(Quote, order.quote_id))
        return self._fulfil(transport, order_id, fresh, first)

    def _cancel(self, payment_id: str) -> None:
        with self.ctx.transaction() as session:
            order, _ = self._order_in(session, payment_id)
            # The account first, then the checkout: the order of `apply` and `Billing.accept`.
            self.engine()._lock_accounts_in(session, [order.account_id])
            checkout = self._locked_checkout(session, order.id)
            if checkout.review or checkout.state not in OPEN_STATES:
                return
            checkout.state = "canceled"  # the order stays payable: cancelled → succeeded
            _event_in(session, order.id, "canceled")
            if order.kind == "topup":
                if order.then_pay_state == "waiting":
                    order.then_pay_state = "kept"  # its «top up and pay» never runs now
                return
            account = session.get(Account, order.account_id, populate_existing=True)
            release_reserve_in(session, account, order, "cancelled")

    # --- the invoice's reserve (spec 4.5: spend_release, spend_late) -------------------------

    def _on_state(self, session, account, order, checkout, old_state: str) -> None:
        """`apply` moved the checkout: a cancel or a failure gives the reserve back, under
        `apply`'s locks; a late success takes it again in `Commerce._fulfill`. A paid topup is
        credited here, in the transaction that records its payment (row 2.6)."""
        if order.kind == "topup":
            from .balance import topup_state_in

            topup_state_in(session, account, order, checkout, old_state, self.ctx.clock.now())
            return
        if checkout.state in ("canceled", "expired"):
            release_reserve_in(session, account, order, "cancelled")
        elif checkout.state in FAILED_STATES:
            release_reserve_in(session, account, order, "failed")

    def _mark_refunded(self, payment_id: str, tg_charge_id: str) -> Payment:
        with self.ctx.transaction() as session:
            order, checkout = self._order_in(session, payment_id)
            record = session.scalar(
                select(PaymentRecord).where(
                    PaymentRecord.order_id == order.id,
                    PaymentRecord.provider == STARS,
                    PaymentRecord.provider_id == tg_charge_id,
                )
            )
            kept = session.get(Setting, _charge_key(order.id, tg_charge_id))
            if checkout.provider != STARS or (record is None and kept is None):
                raise NotFound("Платёж не найден.")
            if record is None:
                # A second charge kept for the owner outside `v5_payments`: refunded once.
                if kept.value.get("refunded_at") is None:
                    kept.value = kept.value | {"refunded_at": self.ctx.clock.now().isoformat()}
                    session.add(
                        Audit(
                            action="payment_refunded",
                            target=order.id,
                            reason="Telegram вернул второе списание звёзд за счёт.",
                            details={"provider": STARS},
                        )
                    )
                return self._payment_in(session, order)
            terminal, environment, amount = record.terminal, record.environment, record.amount
        # One refund per charge: a repeat finds its `v5_refunds` row and records nothing.
        Billing(self.engine(), terminal, environment, provider=STARS).refund(
            tg_charge_id, "stars", amount, self.ctx.clock.now()
        )
        with self.ctx.transaction() as session:
            return self._payment_in(session, session.get(Order, payment_id))

    # --- merchant links and checks (worker thread) -------------------------------------------

    def _method_facts(self) -> _MethodFacts:
        """Provider keys, the minimum payment and the methods the engine's `payment_methods`
        row enables. A live engine binds every paid quote to a method of that row, so without
        a valid row it accepts none; a non-live engine without the row accepts any."""
        keys = provider_keys(self.ctx)
        with self.ctx.transaction() as session:
            row = session.get(Setting, "payment_methods")
            value = row.value if row is not None else None
        engine = self.engine()
        accepted = frozenset() if engine.live or engine.scoped_payments else None
        minimum = 0
        if value is not None:
            try:
                checked = validate_payment_methods(value)
                minimum = minor(checked["minimum_subscription_amount"])
                accepted = frozenset(m["id"] for m in checked["methods"] if m["enabled"])
            except (DomainError, PaymentError, ValueError):
                minimum, accepted = 0, frozenset()
        return _MethodFacts(keys, minimum, accepted)

    def _bound(self, customer_id: str, quote_id: str) -> str | None:
        """The engine payment method the customer's quote is bound to; None if none or unknown."""
        with self.ctx.transaction() as session:
            try:
                account = self._account(session, customer_id)
            except DomainError:
                return None
            quote = session.scalar(
                select(Quote).where(Quote.id == quote_id, Quote.account_id == account.id)
            )
            if quote is None:
                return None
            return (quote.snapshot.get("payment_method") or {}).get("id")

    @staticmethod
    def _methods(loaded, facts: _MethodFacts) -> list[MerchantMethod]:
        switches = loaded.payments.methods
        return [
            MerchantMethod(id=name, title=PROVIDERS[name].LABEL, min_kop=facts.minimum)
            for name in MERCHANT_PROVIDERS
            if switches.get(name, True)
            and configured(name, facts.keys)
            and (facts.accepted is None or name in facts.accepted)
        ]

    def _merchant(self, wanted: str | None, loaded, facts: _MethodFacts) -> str:
        methods = [method.id for method in self._methods(loaded, facts)]
        if not methods:
            raise SalesClosed(("no_merchant",))
        if wanted is None:
            return methods[0]
        if wanted not in methods:
            raise InvalidInput("Этот способ оплаты недоступен.", "method_unavailable")
        return wanted

    def _request_invoice(self, payment_id: str) -> InvoiceState:
        transport = self.transport()
        with self.ctx.transaction() as session:
            _, checkout = self._order_in(session, payment_id)
            if checkout.provider == STARS:
                raise Conflict("Счёт не по ссылке.", "not_merchant")
        transport.create(payment_id)  # acts only on `prepared` and claims it first: one link
        with self.ctx.transaction() as session:
            order, _ = self._order_in(session, payment_id)
            # The account first, then the checkout: the order of `apply` and `Billing.accept`.
            self.engine()._lock_accounts_in(session, [order.account_id])
            checkout = self._locked_checkout(session, payment_id)
            if _under_review(order, checkout):
                return InvoiceState(status="failed", reason="review")
            if checkout.url and checkout.state not in CHECK_STATES:
                return InvoiceState(status="ready", url=checkout.url)
            stalled = checkout.external_id is None and (
                checkout.state == "unknown"
                or checkout.state == "creating"
                and checkout.next_attempt <= self.ctx.clock.now()
            )
            if checkout.state == "prepared" or (checkout.state == "creating" and not stalled):
                return InvoiceState(status="preparing")
            if stalled or checkout.state in FAILED_STATES:
                # The link never came: the reserve goes back; a late payment takes it again.
                account = session.get(Account, order.account_id, populate_existing=True)
                release_reserve_in(session, account, order, "failed")
            return InvoiceState(status="failed", reason=checkout.last_error or checkout.state)

    def _request_check(self, payment_id: str) -> PaymentCheck:
        transport = self.transport()
        with self.ctx.transaction() as session:
            order, checkout = self._order_in(session, payment_id)
            provider = checkout.provider
            first = _First.of(order, session.get(Quote, order.quote_id))
            paid = first.applied or checkout.state in PAID
            ask = not paid and provider != STARS and checkout.external_id is not None
            wire = transport._wire_in(session, checkout) if ask else None
        if paid:
            settlement = self._fulfil(transport, payment_id, False, first)
            return PaymentCheck(status="paid", settlement=settlement)
        if wire is not None:
            try:
                event, invoice = asyncio.run(
                    PROVIDERS[provider].get_payment(wire, **transport.options(provider))
                )
                fresh = False
                if event is not None:
                    fresh = transport.apply(provider, event, on_state=self._on_state)
            except PaymentUnavailable:
                return PaymentCheck(status="checking", reason="provider_unavailable")
            except PaymentError as error:
                log.warning(
                    "operation=payment_check payment_id=%s error_type=%s",
                    payment_id,
                    type(error).__name__,
                )
                return PaymentCheck(status="checking", reason="provider_review")
            if invoice is not None:
                transport.attach(payment_id, invoice)
            if event is not None and event.status == "paid":
                settlement = self._fulfil(transport, payment_id, fresh, first)
                return PaymentCheck(status="paid", settlement=settlement)
        with self.ctx.transaction() as session:
            _, checkout = self._order_in(session, payment_id)
            return PaymentCheck(status=CHECK_STATES.get(checkout.state, "unpaid"))

    # --- reading -------------------------------------------------------------------------------

    def _for_payer(self, payment_id: str, payer_tg_id: int) -> Payment | None:
        with self.ctx.transaction() as session:
            order = session.get(Order, payment_id)
            if order is None:
                return None
            account = session.get(Account, _payer_id_in(session, order))
            if account is None or account.telegram_id != payer_tg_id:
                return None
            return self._payment_in(session, order)

    def _payment(self, payment_id: str) -> Payment:
        with self.ctx.transaction() as session:
            order, _ = self._order_in(session, payment_id)
            return self._payment_in(session, order)

    def _stars_topup(self, payment_id: str, tg_charge_id: str) -> int | None:
        """The credit of a stars topup paid by this charge; None for any other payment."""
        with self.ctx.transaction() as session:
            order = session.get(Order, payment_id)
            if order is None or order.kind != "topup":
                return None
            checkout = session.get(Checkout, payment_id)
            if (
                checkout is None
                or checkout.provider != STARS
                or checkout.external_id != tg_charge_id
            ):
                raise NotFound("Платёж не найден.")
            return checkout.amount_minor

    def _settlement(self, payment_id: str, repeated: bool = False) -> Settlement:
        with self.ctx.transaction() as session:
            order = session.get(Order, payment_id)
            return _First.of(order, session.get(Quote, order.quote_id)).settlement(repeated)

    def _payment_in(self, session, order: Order) -> Payment:
        checkout = session.get(Checkout, order.id)
        quote = session.get(Quote, order.quote_id)
        snapshot = quote.snapshot if quote else {}
        if order.kind == "topup" or order.pay_method == "balance":
            return self._balance_payment_in(session, order, checkout, snapshot)
        account = session.get(Account, order.account_id)
        stars = checkout is not None and checkout.provider == STARS
        status = self._status_in(session, order, checkout)
        return Payment(
            id=order.id,
            kind=KINDS.get(snapshot.get("action"), "purchase"),  # type: ignore[arg-type]
            review=_review_in(session, order, checkout, status),
            method="bonus" if checkout is None else "stars" if stars else "merchant",
            status=status,
            payer_tg_user_id=account.telegram_id if account else None,
            created_at=order.created_at,
            terms=_terms(snapshot),
            amount_kop=None if stars else (checkout.amount_minor if checkout else 0),
            amount_stars=checkout.provider_amount if stars else None,
            subscription_id=order.subscription_id or snapshot.get("subscription_id"),
            quote_id=order.quote_id,
            confirmation_url=checkout.url if checkout and status == "pending" else None,
            expires_at=order.created_at + STARS_TTL if stars else None,
        )

    @staticmethod
    def _main_record_in(session, order: Order, checkout) -> PaymentRecord | None:
        records = list(
            session.scalars(select(PaymentRecord).where(PaymentRecord.order_id == order.id))
        )
        return next(
            (r for r in records if checkout and r.provider_id == checkout.external_id),
            records[0] if records else None,
        )

    @classmethod
    def _base_status_in(cls, session, order: Order, checkout) -> PaymentStatus:
        """The status of an order by its checkout and `v5_payments` rows only."""
        main = cls._main_record_in(session, order, checkout)
        return _status(order, checkout, main, _events_in(session, checkout))

    def _status_in(self, session, order: Order, checkout) -> PaymentStatus:
        """With its provider refund and dispute events replayed (row 2.6)."""
        from .referrals import order_status_in

        main = self._main_record_in(session, order, checkout)
        base = _status(order, checkout, main, _events_in(session, checkout))
        # A refund the engine recorded is the whole payment; one the provider's checkout
        # reported has no amount, so the ledger decides (review of 892eb86).
        by_provider = base in ("refunded", "charged_back") and not (
            main is not None and main.status == "refunded"
        )
        return order_status_in(session, order, base, by_provider=by_provider)

    def _order_event(self, payment_id: str, kind: str, ref: str, amount_kop: int):
        from .referrals import PAID_STATUSES, order_event_in, order_won_in

        now = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            order, checkout = self._order_in(session, payment_id)
            if checkout.provider == STARS:
                raise Conflict("Провайдер сообщает только об оплатах по ссылке.", "not_merchant")
            base = self._base_status_in(session, order, checkout)
            if kind == "dispute_won":
                order_won_in(session, payment_id, ref, base, now)
                return None
            if self._status_in(session, order, checkout) not in PAID_STATUSES:
                raise Conflict("Платёж не оплачен.", "not_paid")
            return order_event_in(session, payment_id, kind, ref, amount_kop, now)

    def _is_topup(self, payment_id: str) -> bool:
        with self.ctx.transaction() as session:
            order = session.get(Order, payment_id)
            if order is None:
                raise NotFound("Платёж не найден.")
            return order.kind == "topup"

    def _balance_payment_in(self, session, order: Order, checkout, snapshot) -> Payment:
        """A topup (`kind` topup) or an order paid from the balance as the port shows it."""
        from .balance import balance_status, kop_exact, then_pay_quote_id, topup_status

        payer = session.get(Account, _payer_id_in(session, order))
        common = {
            "id": order.id,
            "payer_tg_user_id": payer.telegram_id if payer else None,
            "created_at": order.created_at,
            "terms": _terms(snapshot),
        }
        if order.pay_method == "balance":
            status = balance_status(order)
            return Payment(
                kind=KINDS.get(snapshot.get("action"), "purchase"),  # type: ignore[arg-type]
                method="balance",
                status=status,
                review=_review_in(session, order, checkout, status),
                amount_kop=kop_exact(order.amount),
                subscription_id=order.subscription_id or snapshot.get("subscription_id"),
                quote_id=order.quote_id,
                **common,
            )
        stars = checkout is not None and checkout.provider == STARS
        status = topup_status(order, checkout)
        if status == "pending" and checkout is not None and checkout.review:
            # Row 3.8: a topup sent to review is never paid again by its link. Paid by the
            # provider, it shows as received and on review (not credited: `topup_status` keeps
            # the money state); else as failed.
            status = "succeeded" if _paid_in_review(_events_in(session, checkout)) else "failed"
        return Payment(
            kind="topup",
            review=_review_in(session, order, checkout, status),
            method="stars" if stars else "merchant",
            status=status,
            amount_kop=None if stars else kop_exact(order.amount),
            amount_stars=checkout.provider_amount if stars else None,
            confirmation_url=checkout.url if checkout and status == "pending" else None,
            expires_at=order.created_at + STARS_TTL if stars else None,
            then_pay_quote_id=then_pay_quote_id(order),
            **common,
        )

    # --- helpers -------------------------------------------------------------------------------

    def _quote_in(self, session, account: Account, quote_id: str, now: datetime) -> Quote:
        quote = session.scalar(
            select(Quote).where(Quote.id == quote_id, Quote.account_id == account.id)
        )
        if quote is None:
            raise NotFound("Расчёт не найден.")
        if quote.expires_at <= now:
            raise Stale("Расчёт устарел. Рассчитайте цену ещё раз.", "quote_expired")
        return quote

    @staticmethod
    def _order_in(session, payment_id: str) -> tuple[Order, Checkout]:
        order = session.get(Order, payment_id)
        checkout = session.get(Checkout, payment_id) if order is not None else None
        if order is None or checkout is None:
            raise NotFound("Платёж не найден.")
        return order, checkout

    @staticmethod
    def _locked_checkout(session, order_id: str) -> Checkout:
        return session.scalar(
            select(Checkout)
            .where(Checkout.id == order_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    def _account(self, session, customer_id: str, lock: bool = False) -> Account:
        try:
            identifier = int(customer_id)
        except (TypeError, ValueError):
            raise NotFound("Пользователь не найден.") from None
        if not 0 < identifier < 2**63:
            raise NotFound("Пользователь не найден.")
        return self.engine()._account(session, identifier, lock)

    def _own(self, s: ShopScope) -> None:
        if s != self.ctx.scope:
            raise NotFound("Платёж не найден.")

    async def _run(self, fn: Callable[..., T], *args: Any) -> T:
        """Blocking engine and provider work in a worker thread.

        A lost connection, a deadlock or a lock timeout is `TemporaryFailure`: the transaction
        rolled back, so the repeat finds nothing written. Engine refusals become core errors.
        Provider errors are re-raised without their cause: a key model's error holds the keys.
        """
        try:
            # The engine checks quotes on the shop's clock, as the catalog stamped them.
            return await self.ctx.run(on_the_shop_clock(self.ctx.clock.now, lambda: fn(*args)))
        except OperationalError:
            raise TemporaryFailure("База данных временно недоступна.") from None
        except DBAPIError as error:
            code = getattr(getattr(error, "orig", None), "sqlstate", None)
            if error.connection_invalidated or code in ("40001", "40P01", "55P03"):
                raise TemporaryFailure("База данных временно недоступна.") from None
            raise
        except PaymentRejected:
            raise Conflict("Провайдер отклонил запрос.", "provider_rejected") from None
        except ValidationError:
            # The installation's provider keys stopped passing their model.
            raise Conflict(
                "Ключи платёжной системы не настроены.", "provider_keys_invalid"
            ) from None
        except DomainError as error:
            if type(error) is not DomainError:
                raise
            raise _core_error(error) from None


@dataclass(frozen=True)
class _First:
    """What a settlement says, read before the fulfilment that may fail."""

    payment_id: str
    kind: str
    subscription_id: str | None
    applied: bool
    grant_end: datetime | None

    @classmethod
    def of(cls, order: Order, quote: Quote) -> _First:
        kind = QUOTE_KINDS[quote.snapshot["action"]]
        # A credited topup is never `fulfilled_at`: the engine's reports read those as orders.
        applied = order.fulfilled_at is not None or (
            kind == "topup" and order.status != "awaiting_payment"
        )
        ends = quote.snapshot.get("resulting_expires_at")
        grants = applied and kind in ("purchase", "renewal") and ends
        return cls(
            payment_id=order.id,
            kind=kind,
            subscription_id=order.subscription_id or quote.snapshot.get("subscription_id"),
            applied=applied,
            grant_end=datetime.fromisoformat(ends) if grants else None,
        )

    def settlement(self, repeated: bool) -> Settlement:
        return Settlement(
            payment_id=None if self.kind == "downgrade" else self.payment_id,
            state="applied" if self.applied else "pending",
            kind=self.kind,  # type: ignore[arg-type]
            subscription_id=self.subscription_id,
            grant_end=self.grant_end,
            repeated=repeated,
        )

    def pending(self, repeated: bool) -> Settlement:
        return Settlement(
            payment_id=self.payment_id,
            state="pending",
            kind=self.kind,  # type: ignore[arg-type]
            subscription_id=self.subscription_id,
            repeated=repeated,
        )


def _payer_id_in(session, order: Order) -> int:
    """Whose payment this is: the account charged for a balance payment (it stays when the
    subscription moves, spec 4.4), else the order's account."""
    if order.pay_method == "balance":
        from .balance import charged_account_in

        return charged_account_in(session, order.id)
    return order.account_id


def _core_error(error: DomainError) -> DomainError:
    """An engine refusal as the core's error class; the code and text stay the engine's."""
    code = error.code
    if code == "not_found":
        return NotFound(error.message)
    if code == "account_blocked":
        return Forbidden(error.message, code)
    if code == "legal_consent_required":
        return TermsRequired(error.message)
    if code in CLOSED:
        return SalesClosed((CLOSED[code],), error.message)
    if code in ("quote_expired", "quote_stale", "panel_product_changed"):
        return Stale(error.message, code)
    if code == "bonus_insufficient":
        return Stale(error.message, "bonus_changed")
    if error.status == 400:
        return InvalidInput(error.message, code)
    return Conflict(error.message, code)


def _event(order: Order, checkout: Checkout, account: Account | None, fact: PaymentFact):
    """The fact as the old transport's event; its checks and amounts stay the transport's."""
    try:
        if fact.source == "stars":
            if fact.tg_charge_id is None or fact.amount_stars is None:
                raise InvalidInput("Нет данных об оплате звёздами.", "fact_incomplete")
            # The payer was checked on `pre_checkout_query` (`for_payer`); Telegram charges only
            # through the bot's own invoice, and the fact carries no other payer.
            return PaymentEvent(
                external_id=fact.tg_charge_id,
                order_id=order.id,
                amount_minor=fact.amount_stars,
                currency="XTR",
                status="paid",
                telegram_user_id=str(account.telegram_id) if account else None,
            )
        external = fact.provider_payment_id or checkout.external_id
        if external is None or fact.amount_kop is None:
            raise InvalidInput("Нет данных об оплате провайдера.", "fact_incomplete")
        return PaymentEvent(
            external_id=external,
            order_id=order.id,
            amount_minor=fact.amount_kop,
            currency=checkout.currency,
            status="paid",
        )
    except PaymentError:
        raise InvalidInput("Неверный идентификатор оплаты.", "fact_invalid") from None


def _other(external: str | None, charge: str) -> bool:
    """A charge other than the one recorded on the checkout. `stars-invoice-*` is the mark of
    an invoice the old bot sent, not a charge: the first charge replaces it."""
    return external is not None and not external.startswith("stars-invoice-") and external != charge


def _charge_key(order_id: str, charge: str) -> str:
    return "stars-charge:" + hashlib.sha256(f"{order_id}:{charge}".encode()).hexdigest()[:40]


def _known_event(session, order_id: str, status: str) -> bool:
    return (
        session.scalar(
            select(CheckoutEvent.id).where(
                CheckoutEvent.checkout_id == order_id, CheckoutEvent.status == status
            )
        )
        is not None
    )


def _event_in(session, order_id: str, status: str) -> None:
    if not _known_event(session, order_id, status):
        session.add(CheckoutEvent(checkout_id=order_id, status=status))


def _queue(session, order_id: str, charge: str, stars: int | None, at: datetime) -> None:
    """A second stars charge in the owner's operations queue (plan 3.5)."""
    from .jobs import put_operation

    digest = hashlib.sha256(f"{order_id}:{charge}".encode()).hexdigest()[:40]
    put_operation(
        session,
        OperationRecord(
            kind="payment_event",
            id="charge:" + digest,
            state="manual_review",
            created_at=at,
            details=(("Платёж", order_id), ("Списание", charge), ("Звёзды", str(stars))),
            hint="Telegram списал звёзды второй раз за один счёт. Верните звёзды пользователю.",
            can_resolve=True,
        ),
    )


def _status(
    order: Order,
    checkout: Checkout | None,
    record: PaymentRecord | None,
    events: frozenset[str] = frozenset(),
) -> PaymentStatus:
    """The spec 4.5 status of an order; `events` are the statuses of its `CheckoutEvent`s."""
    if record is not None and record.status == "refunded":
        return "refunded"
    if checkout is None:
        return "succeeded" if order.fulfilled_at is not None else "pending"
    if checkout.provider_status in ("refund", "refunded"):
        return "refunded"
    if checkout.provider_status == "chargeback":
        return "charged_back"
    if "paid" in events and events & REVERSED_EVENTS:
        # Plan 10.16: a confirmed payment the provider took back stays returned, whatever it
        # reported after (expired, canceled, a repeated paid): events are kept one per status.
        return "charged_back" if "chargeback" in events else "refunded"
    if order.fulfilled_at is not None or record is not None or checkout.state in PAID:
        return "succeeded"
    if checkout.review and _paid_in_review(events):
        # Row 3.8 (R6, lead decision L2): the provider confirmed the payment, then the order
        # went to review before it was recorded. A later expired or canceled event does not
        # undo the payment; only a refund or a chargeback does.
        return "succeeded"
    if checkout.state in ("canceled", "expired"):
        return "cancelled"
    if (
        checkout.state in FAILED_STATES
        or (checkout.state == "unknown" and checkout.external_id is None)
        or _under_review(order, checkout)
    ):
        # An unpaid order under review is not paid again: no link, no stars invoice (row 3.8).
        return "failed"
    return "pending"


REVERSED_EVENTS = frozenset({"refund", "refunded", "chargeback"})
"""Provider events that take a payment back: a paid order in review stays unpaid after one."""


def _events_in(session, checkout: Checkout | None) -> frozenset[str]:
    if checkout is None:
        return frozenset()
    query = select(CheckoutEvent.status).where(CheckoutEvent.checkout_id == checkout.id)
    return frozenset(session.scalars(query))


def _paid_in_review(events: frozenset[str]) -> bool:
    """The provider confirmed the payment and took nothing back (lead decision L2)."""
    return "paid" in events and not events & REVERSED_EVENTS


def _review_in(session, order: Order, checkout: Checkout | None, status: str) -> bool:
    """`Payment.review` (row 3.8): a payment the customer made whose order waits for the
    owner: the engine's review states, a provider review after the confirmed payment, or a
    provisioning job that stopped."""
    if status != "succeeded":
        return False
    if order.status in REVIEW_STATES:
        return True
    if checkout is not None and checkout.review and _paid_in_review(_events_in(session, checkout)):
        return True
    job = session.scalar(select(Job.state).where(Job.key == "provision:" + order.id))
    return job in PROVISION_REVIEW


def _under_review(order: Order, checkout: Checkout) -> bool:
    """The provider (`apply`: review, locked, refund) or the engine sent the order to review."""
    return checkout.review or order.status in REVIEW_STATES


def save_terms(quote: Any, terms: LegalEdition | None) -> None:
    """Keeps the terms edition of the order in its quote snapshot (`_terms` reads it back)."""
    saved = None
    if terms is not None:
        saved = {
            "id": terms.id,
            "version": terms.version,
            "template_version": terms.template_version,
            "conditions_hash": terms.conditions_hash,
        }
    quote.snapshot = quote.snapshot | {SNAPSHOT_KEY: {"terms": saved}}


def _terms(snapshot: Mapping[str, Any]) -> LegalEdition:
    """The terms edition of the invoice. An invoice of an installation without documents, or
    of the old bot, has none: `Payment.terms` needs a value, so it is the core's
    `NO_DOCUMENTS` edition, which pre_checkout lets through (plan 10.13)."""
    saved = (snapshot.get(SNAPSHOT_KEY) or {}).get("terms")
    if not saved:
        return NO_DOCUMENTS
    return LegalEdition(kind="terms", **saved)


def make(ctx: StandaloneContext) -> tuple[StandalonePayments, StandalonePayments]:
    """The `Payments` and `MerchantGateway` of the installation: one object for both."""
    ports = StandalonePayments(ctx)
    return ports, ports
