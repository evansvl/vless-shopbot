"""Standalone `Balance`: the main balance of spec 4.13 (plan 3.3, row 2.6).

Storage (migration `shop_0025`): `v5_accounts.balance_kop` and its journal `v5_balance_ledger`;
a topup is an engine order (`v5_orders.kind` topup) with its provider checkout, so links, stars
invoices, webhooks and checks work as for any invoice (row 2.3); an order paid from the balance
is an engine order with `pay_method` balance and no checkout. Provider events of a topup are
`v5_payment_refund_events`. Every money decision comes from `vless_shopbot_core.money`; this
module only reads the rows the rules need, under the locks the spec asks for, and writes the
rows they return (`ON CONFLICT DO NOTHING`, balances changed only for rows actually inserted):

- a topup is credited in the transaction that records its payment (`credit_topup_in`, called
  by the checkout transport while it holds the account and checkout locks), with its referral
  accruals (`money.referrals.accrue`); a topup is never applied as an order and is never a
  `v5_payments` row, so it does not end a «first purchase»;
- «top up and pay»: the order's quote is kept in `then_pay`; on pending -> succeeded the topup is
  marked due and `run_then_pay` prices the order again and pays it from the balance with the
  request key `then_pay:<topup id>` (`money.balance.decide_then_pay`), at most once. A late
  success, a changed price or an unavailable order keeps the money on the balance;
- a balance payment is placed by the engine's `create_order` (its checks, bonus and promo
  reservation) and charged and applied in the same transaction (`charge_in`, through
  `PaymentsEngine`): `money.balance.charge_order`, then `Commerce._fulfill`. It cancels the
  customer's pending «top up and pay» topups in that transaction;
- provider refunds and disputes of a topup: the event row first, the reversal, the shortfall
  and the referral reversals only when the row is new; a dispute after a won one goes to the
  operations queue (`record_manual_review`).

Bonuses stay where the running bot keeps them (`v5_accounts.bonus_balance`, `bonus_reserved`,
journal `v5_bonus_ledger` keyed by `operation`); rows written here also fill the spec fields
(`kind`, `payment_id`, `level`, `ref`, `comment`, `created_by`). The available bonus balance is
`bonus_balance - bonus_reserved`.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from shop_bot.port.models import Checkout, CheckoutEvent
from vless_shopbot_core.errors import (
    Conflict,
    DomainError,
    NotFound,
    SalesClosed,
    Stale,
    TemporaryFailure,
)
from vless_shopbot_core.models import (
    BalanceAccount,
    LedgerEntry,
    LedgerPage,
    Outgoing,
    Payment,
    PaymentStatus,
    SalesStatus,
    Settlement,
    ShopScope,
    TopupRequest,
)
from vless_shopbot_core.money.balance import (
    BalanceEntry,
    BalancePayment,
    KeepOnBalance,
    RefundEvent,
    Requote,
    ThenPay,
    ThenPaySnapshot,
    TopupPayment,
    balance_refund,
    charge_order,
    decide_then_pay,
    dispute_won,
    history_page,
    owner_adjustment,
    plan_topup,
    refund_status,
    refund_totals,
    settle_topup,
    superseded_then_pay,
    topup_reversal,
    won_ref,
)
from vless_shopbot_core.money.referrals import (
    JournalEntry,
    accrue,
    active_levels,
    dispute_ref,
    referral_chain,
    restore_after_dispute,
    reverse,
)
from vless_shopbot_core.money.review import ManualReview
from vless_shopbot_core.texts import render
from vless_shopbot_infrastructure.db import (
    Account,
    Audit,
    BalanceLedger,
    Ledger,
    Order,
    PaymentRefundEvent,
    Quote,
    ReferralLedger,
    uid,
)

from .context import StandaloneContext
from .payments import (
    FAILED_STATES,
    OPEN_STATES,
    SNAPSHOT_KEY,
    STARS,
    BalanceOpening,
    StandalonePayments,
    configured,
    opening_balance,
    provider_context,
    save_terms,
)
from .store.catalog import quote_from_json, quote_to_json
from .store.common import rubles

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from vless_shopbot_core.settings import ShopSettings

__all__ = [
    "CREDITED",
    "SETTINGS",
    "StandaloneBalance",
    "charge_in",
    "credit_topup_in",
    "make",
    "topup_state_in",
    "topup_status",
]

log = logging.getLogger(__name__)

CREDITED = "credited"
"""`v5_orders.status` of a credited topup; never `paid`, which the engine counts as a purchase."""
TOPUP_STATUSES: dict[str, PaymentStatus] = {
    CREDITED: "succeeded",
    "refunded": "refunded",
    "charged_back": "charged_back",
}
WAITING, DUE, DONE, KEPT, NOTIFY = "waiting", "due", "done", "kept", "notify"
"""`then_pay_state`: the topup is pending; paid, the order is to be paid; paid; not paid;
not paid and the customer is still to be told to place the order again (spec 4.13)."""
OPEN_THEN_PAY = (DUE, NOTIFY)
"""States `run_due` works on: an order to pay or a customer to tell."""
KEPT_TEXT = "then_pay_failed"

SETTINGS: ContextVar[ShopSettings | None] = ContextVar("standalone_balance_settings", default=None)
"""The shop settings of the current settlement: referral levels for a topup credited inside the
checkout transport's transaction, where the async `SettingsSource` cannot be awaited."""

BONUS_KINDS = {
    "spend:": "spend",
    "referral_payment:": "referral",
    "reversal:": "referral_reversal",
}
"""Kinds of `v5_bonus_ledger` rows of older versions, by the prefix of their `operation`."""

ADJUSTMENT_ACTION = "balance_adjustment"
REFUND_ACTION = "balance_refund"


# --- reading -------------------------------------------------------------------------------------


def rubles_text(amount_kop: int) -> str:
    """An amount for a message: «150 ₽» or «150,50 ₽»."""
    whole, kop = divmod(amount_kop, 100)
    return f"{whole} ₽" if kop == 0 else f"{whole},{kop:02d} ₽"


def kop_floor(rubles_value: Decimal) -> int:
    """Kopecks of an engine amount in rubles, rounded down (bonuses as `Catalog.quote` uses)."""
    return int((Decimal(rubles_value) * 100).to_integral_value(rounding=ROUND_FLOOR))


def kop_exact(rubles_value: Decimal) -> int:
    """Kopecks of an amount the engine keeps in whole kopecks; anything else is an error."""
    value = Decimal(rubles_value) * 100
    if value != value.to_integral_value():
        raise ValueError(f"not a whole number of kopecks: {rubles_value}")
    return int(value)


def bonus_available(account: Account) -> int:
    """Bonuses the customer may spend: the balance less invoice reserves; may be negative."""
    return kop_floor((account.bonus_balance or 0) - (account.bonus_reserved or 0))


def bonus_kind(row: Ledger) -> str:
    """The spec kind of a bonus row; rows of older versions by their `operation`."""
    if row.kind:
        return row.kind
    for prefix, kind in BONUS_KINDS.items():
        if row.operation.startswith(prefix):
            return kind
    return "adjustment"  # owner grants and imported balances of the old bot


def history_in(session: Session, account_id: int) -> list[LedgerEntry]:
    """Rows of «История операций»: main balance and bonus journals (spec 4.13)."""
    entries = [
        LedgerEntry(
            id=str(row.id),
            account="balance",
            kind=row.kind,
            amount_kop=row.amount_kop,
            created_at=row.created_at,
            payment_id=row.payment_id,
        )
        for row in session.scalars(
            select(BalanceLedger).where(BalanceLedger.account_id == account_id)
        )
    ]
    for row in session.scalars(select(Ledger).where(Ledger.account_id == account_id)):
        amount = Decimal(row.amount) * 100
        entries.append(
            LedgerEntry(
                id=row.id,
                account="bonus",
                kind=bonus_kind(row),
                amount_kop=int(amount.to_integral_value()),
                created_at=row.created_at,
                payment_id=row.payment_id,
            )
        )
    return entries


def then_pay_snapshot(order: Order) -> ThenPaySnapshot | None:
    """`then_pay` of a topup as the money rules see it: the whole result of its quote."""
    if not order.then_pay:
        return None
    quote = quote_from_json(order.then_pay["quote"])
    return ThenPaySnapshot(
        quote.id, quote.total_kop, quote.bonus_kop, order.then_pay.get("promo_code"), quote.lines
    )


def topup_payment(order: Order, status: PaymentStatus) -> TopupPayment:
    """A topup order as `money.balance` sees it; its credit is the order amount."""
    return TopupPayment(
        id=order.id,
        customer_id=str(order.account_id),
        status=status,
        credit_kop=kop_exact(order.amount),
        then_pay=then_pay_snapshot(order),
        balance_shortfall_kop=order.balance_shortfall_kop or 0,
    )


def topup_status(order: Order, checkout: Checkout | None) -> PaymentStatus:
    """The spec 4.5 status of a topup: its own once credited, else its checkout's."""
    if order.status in TOPUP_STATUSES:
        return TOPUP_STATUSES[order.status]
    if checkout is None:
        return "pending"
    if checkout.state in ("canceled", "expired"):
        return "cancelled"
    if checkout.state in FAILED_STATES or (
        checkout.state == "unknown" and checkout.external_id is None
    ):
        return "failed"
    return "pending"


def pending_topups_in(session: Session, account_id: int) -> list[TopupPayment]:
    """The customer's «top up and pay» topups that may still be paid as they are (pending)."""
    rows = session.execute(
        select(Order, Checkout)
        .join(Checkout, Checkout.id == Order.id)
        .where(Order.account_id == account_id, Order.then_pay_state == WAITING)
    ).all()
    return [
        topup_payment(order, topup_status(order, checkout))
        for order, checkout in rows
        # A topup sent to review is never paid by its link again (row 3.8).
        if topup_status(order, checkout) == "pending" and not checkout.review
    ]


def refund_events_in(session: Session, payment_id: str) -> list[RefundEvent]:
    return [
        RefundEvent(
            row.payment_id,
            row.ref,
            row.kind,  # type: ignore[arg-type]
            row.amount_kop,
            row.reversed_kop,
            row.shortfall_kop,
        )
        for row in session.scalars(
            select(PaymentRefundEvent).where(PaymentRefundEvent.payment_id == payment_id)
        )
    ]


def journal_entries_in(session: Session, payment_id: str) -> list[JournalEntry]:
    """Referral accruals, reversals and restores of one payment in both journals (spec 4.14)."""
    entries = [
        JournalEntry(
            journal="bonus",
            kind=row.kind,
            customer_id=str(row.account_id),
            amount_kop=kop_exact(row.amount),
            level=row.level,
            payment_id=row.payment_id,
            ref=row.ref,
            comment=row.comment,
            created_by=row.created_by,
        )
        for row in session.scalars(
            select(Ledger).where(
                Ledger.payment_id == payment_id,
                Ledger.kind.in_(("referral", "referral_reversal", "referral_restore")),
            )
        )
    ]
    entries += [
        JournalEntry(
            journal="referral",
            kind=row.kind,
            customer_id=str(row.account_id),
            amount_kop=row.amount_kop,
            level=row.level,
            payment_id=row.payment_id,
            withdrawal_id=row.withdrawal_id,
            ref=row.ref,
            comment=row.comment,
            created_by=row.created_by,
        )
        for row in session.scalars(
            select(ReferralLedger).where(ReferralLedger.payment_id == payment_id)
        )
    ]
    return entries


def referral_chain_in(session: Session, account_id: int) -> tuple[str, ...]:
    """Inviters up `v5_accounts.referrer_id`, level 1 first (`money.referrals.referral_chain`)."""
    referred_by: dict[str, str | None] = {}
    current: int | None = account_id
    while current is not None and str(current) not in referred_by and len(referred_by) <= 3:
        referrer = session.scalar(select(Account.referrer_id).where(Account.id == current))
        referred_by[str(current)] = str(referrer) if referrer is not None else None
        current = referrer
    return referral_chain(str(account_id), referred_by)


# --- writing -------------------------------------------------------------------------------------


def write_balance_in(
    session: Session, entries: Iterable[BalanceEntry | None], at: datetime
) -> tuple[BalanceEntry, ...]:
    """Inserts the rows with `ON CONFLICT DO NOTHING` and moves `balance_kop` by the inserted.

    The caller holds the lock of the customer row; the update is still conditional
    (`balance_kop + amount >= 0`), so the balance never goes below zero (spec 3.3).
    """
    written = []
    for entry in entries:
        if entry is None:
            continue
        account_id = int(entry.customer_id)
        inserted = session.scalar(
            insert(BalanceLedger)
            .values(
                account_id=account_id,
                kind=entry.kind,
                amount_kop=entry.amount_kop,
                payment_id=entry.payment_id,
                ref=entry.ref,
                comment=entry.comment,
                created_by=entry.created_by,
                created_at=at,
            )
            .on_conflict_do_nothing()
            .returning(BalanceLedger.id)
        )
        if inserted is None:
            continue
        moved = session.execute(
            update(Account)
            .where(Account.id == account_id, Account.balance_kop + entry.amount_kop >= 0)
            .values(balance_kop=Account.balance_kop + entry.amount_kop)
            .execution_options(synchronize_session="fetch")
        )
        if moved.rowcount != 1:
            raise RuntimeError(f"balance of {account_id} would go below zero: {entry.kind}")
        written.append(entry)
    return tuple(written)


def _bonus_operation(entry: JournalEntry) -> str:
    """The `v5_bonus_ledger.operation` key of a referral row: its spec key, hashed if long."""
    key = ":".join(
        str(part if part is not None else "")
        for part in (entry.kind, entry.payment_id, entry.customer_id, entry.level, entry.ref)
    )
    if len(key) <= 200:
        return key
    return entry.kind + ":" + hashlib.sha256(key.encode()).hexdigest()


def write_journal_in(
    session: Session, entries: Iterable[JournalEntry], at: datetime
) -> tuple[JournalEntry, ...]:
    """Writes referral rows to the bonus or referral journal; balances move by the inserted.

    Bonus rows: `v5_bonus_ledger` keyed by `operation` and `v5_accounts.bonus_balance` in
    rubles. Referral rows: `v5_referral_ledger` and `v5_accounts.referral_balance_kop`.
    """
    written = []
    for entry in entries:
        account_id = int(entry.customer_id)
        fields = {
            "account_id": account_id,
            "kind": entry.kind,
            "level": entry.level,
            "payment_id": entry.payment_id,
            "ref": entry.ref,
            "comment": entry.comment,
            "created_by": entry.created_by,
            "created_at": at,
        }
        if entry.journal == "bonus":
            amount = Decimal(entry.amount_kop) / 100
            inserted = session.scalar(
                insert(Ledger)
                .values(id=uid(), operation=_bonus_operation(entry), amount=amount, **fields)
                .on_conflict_do_nothing()
                .returning(Ledger.id)
            )
            change = {"bonus_balance": Account.bonus_balance + amount}
        else:
            inserted = session.scalar(
                insert(ReferralLedger)
                .values(amount_kop=entry.amount_kop, withdrawal_id=entry.withdrawal_id, **fields)
                .on_conflict_do_nothing()
                .returning(ReferralLedger.id)
            )
            change = {"referral_balance_kop": Account.referral_balance_kop + entry.amount_kop}
        if inserted is None:
            continue
        session.execute(
            update(Account)
            .where(Account.id == account_id)
            .values(**change)
            .execution_options(synchronize_session="fetch")
        )
        written.append(entry)
    return tuple(written)


def insert_event_in(session: Session, event: RefundEvent, at: datetime) -> bool:
    """The first write of a provider event: True when its row is new (`event_is_new`)."""
    inserted = session.scalar(
        insert(PaymentRefundEvent)
        .values(
            payment_id=event.payment_id,
            kind=event.kind,
            ref=event.ref,
            amount_kop=event.amount_kop,
            reversed_kop=event.reversed_kop,
            shortfall_kop=event.shortfall_kop,
            created_at=at,
        )
        .on_conflict_do_nothing()
        .returning(PaymentRefundEvent.id)
    )
    return inserted is not None


def cancel_topup_in(session: Session, topup_id: str) -> None:
    """A pending «top up and pay» topup is cancelled: its `then_pay` never runs (spec 4.13).

    The caller holds the customer's lock. The invoice stays payable at the provider: a late
    success is credited and keeps the money on the balance.
    """
    checkout = session.scalar(
        select(Checkout)
        .where(Checkout.id == topup_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    order = session.get(Order, topup_id, populate_existing=True)
    if checkout is not None and checkout.state in OPEN_STATES and not checkout.review:
        checkout.state = "canceled"
        known = session.scalar(
            select(CheckoutEvent.id).where(
                CheckoutEvent.checkout_id == topup_id, CheckoutEvent.status == "canceled"
            )
        )
        if known is None:
            session.add(CheckoutEvent(checkout_id=topup_id, status="canceled"))
    if order.then_pay_state == WAITING:
        order.then_pay_state = KEPT
    session.flush()


def keep_due_in(session: Session, account_id: int, paying_topup_id: str | None) -> None:
    """A payment from the balance ends every «top up and pay» still due for the customer.

    A credited topup whose order was not paid yet (a crash or restart between the credit and
    `run_then_pay`) is no longer pending, so `charge_order` does not cancel it; it would pay
    its order a second time on a later settlement. The money stays on the balance (spec 4.13).
    The caller holds the customer's lock.
    """
    due = session.scalars(
        select(Order)
        .where(
            Order.account_id == account_id,
            Order.then_pay_state == DUE,
            Order.id != (paying_topup_id or ""),
        )
        .with_for_update()
    )
    for topup in due:
        topup.then_pay_state = KEPT
        topup.then_pay = {**topup.then_pay, "reason": "paid_from_balance"}


def _audit(session: Session, action: str, target: str, reason: str, details: dict) -> None:
    session.add(Audit(action=action, target=target, reason=reason[:500], details=details))


# --- the topup's transitions (inside the checkout transport's transaction) ---------------------


def _prev_status(old_state: str) -> PaymentStatus:
    """The spec 4.5 status of a topup whose checkout was in `old_state` before its payment."""
    if old_state in ("canceled", "expired"):
        return "cancelled"
    if old_state in FAILED_STATES:
        return "failed"
    return "pending"


def topup_state_in(
    session: Session,
    account: Account,
    order: Order,
    checkout: Checkout,
    old_state: str,
    at: datetime,
) -> None:
    """The checkout of a topup changed state under the transport's locks (row 2.3 `on_state`).

    Paid: the topup is credited now. Cancelled or failed: its `then_pay` will never run.
    """
    if checkout.state == "paid":
        credit_topup_in(session, account, order, checkout, _prev_status(old_state), at)
    elif order.then_pay_state == WAITING and topup_status(order, checkout) != "pending":
        order.then_pay_state = KEPT


def credit_topup_in(
    session: Session,
    account: Account,
    order: Order,
    checkout: Checkout,
    prev: PaymentStatus,
    at: datetime,
) -> bool:
    """A confirmed topup: the `topup` row, the balance and the referral accruals, once.

    `money.balance.settle_topup` decides the row and whether `then_pay` may run: only a
    pending topup marks it due, a late success keeps the money (spec 4.13). The order itself
    becomes `credited` and its checkout `fulfilled`, so the old recovery never applies it.
    False when the topup was credited before.
    """
    if order.status != "awaiting_payment":
        return False
    settings = SETTINGS.get()
    if settings is None:
        raise RuntimeError("a topup is credited only with the shop settings loaded")
    balance = session.scalar(
        select(Account.balance_kop).where(Account.id == account.id).with_for_update()
    )
    topup = topup_payment(order, prev)
    result = settle_topup(topup, balance_kop=balance, bonus_balance_kop=bonus_available(account))
    write_balance_in(session, result.entries, at)
    order.status = CREDITED
    checkout.state = "fulfilled"
    if order.then_pay_state is not None:
        late = (
            isinstance(result.then_pay, KeepOnBalance) and result.then_pay.reason == "late_success"
        )
        order.then_pay_state = NOTIFY if late or order.then_pay_state != WAITING else DUE
    referrals = settings.referrals
    write_journal_in(
        session,
        accrue(
            payment_id=order.id,
            amount_kop=topup.credit_kop,
            chain=referral_chain_in(session, account.id),
            levels=active_levels(referrals),
            withdrawal_enabled=referrals.withdrawal.enabled,
        ),
        at,
    )
    session.flush()
    return True


def credit_paid_topup(db: Any, engine: Any, payment_id: str, at: datetime) -> None:
    """Credits a topup whose checkout is paid but which was not credited yet.

    For a payment recorded without the ports' transport hook: provider polling of the old
    recovery, the old webhook route, `accept_stars_payment`. The status before the payment
    comes from the checkout's events; without settings of a settlement they are read here.
    """
    settings = SETTINGS.get()
    if settings is None:
        from .settings import stored_shop_settings

        settings = stored_shop_settings(db)
    token = SETTINGS.set(settings)
    try:
        _credit_paid_topup(db, engine, payment_id, at)
    finally:
        SETTINGS.reset(token)


def _credit_paid_topup(db: Any, engine: Any, payment_id: str, at: datetime) -> None:
    with db.transaction() as session:
        order = session.get(Order, payment_id)
        engine._lock_accounts_in(session, [order.account_id])
        checkout = session.scalar(
            select(Checkout)
            .where(Checkout.id == payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        order = session.get(Order, payment_id, populate_existing=True)
        if order.status != "awaiting_payment" or checkout.review or checkout.state != "paid":
            return
        events = set(
            session.scalars(
                select(CheckoutEvent.status).where(CheckoutEvent.checkout_id == payment_id)
            )
        )
        prev: PaymentStatus = "pending"
        if events & {"canceled", "expired"}:
            prev = "cancelled"
        elif events & set(FAILED_STATES):
            prev = "failed"
        account = session.get(Account, order.account_id, populate_existing=True)
        credit_topup_in(session, account, order, checkout, prev, at)


# --- an order paid from the balance (inside the engine's `create_order`) ------------------------


def charge_in(engine: Any, session: Session, order: Order, opening: BalanceOpening) -> None:
    """Charges the balance and applies the order in `create_order`'s transaction (spec 4.13).

    The engine has locked the customer row, checked the quote and reserved its bonuses and
    promo code. `charge_order` checks the balance and the bonus cap; then the `charge` row,
    the cancellation of pending «top up and pay» topups and `Commerce._fulfill`, which spends
    the bonuses and uses the promo code. Anything refused rolls the whole order back.
    """
    account = session.get(Account, order.account_id, populate_existing=True)
    quote = session.get(Quote, order.quote_id)
    bonus_kop = kop_exact(Decimal(str(quote.snapshot.get("bonus_amount") or "0")))
    if (
        order.quote_id != opening.quote_id
        or kop_exact(order.amount) != opening.total_kop
        or bonus_kop != opening.bonus_kop
    ):
        raise Stale(code="quote_changed")
    charge = charge_order(
        customer_id=str(account.id),
        payment_id=order.id,
        balance_kop=account.balance_kop,
        # `create_order` already reserved this order's bonuses; they are still available to it.
        bonus_balance_kop=bonus_available(account) + bonus_kop,
        total_kop=opening.total_kop,
        bonus_kop=bonus_kop,
        bonus_cap=opening.bonus_cap,
        pending_topups=pending_topups_in(session, account.id),
        paying_topup_id=opening.paying_topup_id,
    )
    if not write_balance_in(session, [charge.entry], opening.at):
        raise Conflict("Оплата этого заказа уже записана.", "charge_exists")
    for topup_id in charge.cancel_topups:
        cancel_topup_in(session, topup_id)
    keep_due_in(session, account.id, opening.paying_topup_id)
    order.pay_method = "balance"
    order.created_at = opening.at
    save_terms(quote, opening.terms)
    engine._fulfill(session, account, order, quote)
    if order.fulfilled_at is None:
        raise Stale("Условия заказа изменились. Рассчитайте цену ещё раз.", "quote_stale")
    spend = session.scalar(select(Ledger).where(Ledger.operation == "spend:" + order.id))
    if spend is not None:  # one operation: the bonus row sits under its charge in the history
        spend.kind, spend.payment_id, spend.created_at = "spend", order.id, opening.at
    if opening.paying_topup_id is not None:
        topup = session.get(Order, opening.paying_topup_id, with_for_update=True)
        if topup.then_pay_state != DUE:
            raise Conflict("Заказ этого пополнения уже оплачен.", "then_pay_done")
        topup.then_pay_state = DONE
        topup.then_pay = {**topup.then_pay, "order_id": order.id}
    opening.charged = True
    session.flush()


# --- the port --------------------------------------------------------------------------------------


class StandaloneBalance:
    """`Balance` of one standalone installation.

    Besides the port it has the operations of the owner and the provider that the core never
    calls: `run_then_pay`, `provider_event`, `refund_to_balance`, `adjust` and `shortfall`.
    """

    def __init__(self, ctx: StandaloneContext):
        self.ctx = ctx

    @property
    def payments(self) -> StandalonePayments:
        return self.ctx.port("payments")

    # --- Balance -----------------------------------------------------------------------------

    async def account(self, s: ShopScope, customer_id: str) -> BalanceAccount:
        """Main and bonus balances; a customer of another shop is `NotFound`."""
        self._own(s)

        def work() -> BalanceAccount:
            with self.ctx.transaction() as session:
                account = self.payments._account(session, customer_id)
                return BalanceAccount(
                    balance_kop=account.balance_kop, bonus_balance_kop=bonus_available(account)
                )

        return await self.payments._run(work)

    async def history(
        self, s: ShopScope, customer_id: str, cursor: str | None = None, limit: int = 10
    ) -> LedgerPage:
        """Main balance and bonus rows, newest first (`money.balance.history_page`)."""
        self._own(s)

        def work() -> list[LedgerEntry]:
            with self.ctx.transaction() as session:
                account = self.payments._account(session, customer_id)
                return history_in(session, account.id)

        return history_page(await self.payments._run(work), cursor, limit)

    async def topup(self, s: ShopScope, customer_id: str, request: TopupRequest) -> Payment:
        """A pending topup priced by `plan_topup`; one per `request_key` (spec 4.13).

        With `then_pay_quote_id` it is «top up and pay»: it cancels the customer's previous
        pending one. The balance off: `Conflict` balance_disabled.
        """
        self._own(s)
        payments = self.payments
        known = await payments._run(self._topup_by_key, customer_id, request.request_key)
        if known is not None:
            return known
        loaded = (await self.ctx.settings()).settings
        sales: SalesStatus = await self.ctx.port("storefront").status(s)
        facts = await payments._run(payments._method_facts)
        prices = loaded.payments
        stars_rate = None
        if request.method == "stars" and prices.stars_enabled and sales.stars_ok:
            stars_rate = prices.stars_rate if configured(STARS, facts.keys) else None
        plan = plan_topup(
            request,
            balance_enabled=loaded.balance.enabled,
            min_payment_kop=prices.min_payment_kop,
            merchant_min_kop=facts.minimum,
            stars_rate=stars_rate,
        )
        if plan.method == "stars":
            provider = STARS
        else:
            if not sales.merchant_ok:
                raise SalesClosed(sales.reasons or ("no_merchant",))
            provider = payments._merchant(request.merchant_method, loaded, facts)
        context = provider_context(provider, facts.keys)
        return await payments._run(self._open_topup, customer_id, request, plan, provider, context)

    async def pay(
        self, s: ShopScope, customer_id: str, quote_id: str, request_key: str
    ) -> Settlement:
        """Pays the order from the main balance in one operation (spec 4.13).

        Short of money: `InsufficientFunds` with the shortfall and nothing written. A repeat
        with the same key returns the first result.
        """
        self._own(s)
        loaded = (await self.ctx.settings()).settings
        sales: SalesStatus = await self.ctx.port("storefront").status(s)
        return await self.payments._run(
            self._place, customer_id, quote_id, request_key, sales, loaded.referrals.bonus_cap
        )

    async def then_paid(self, s: ShopScope, customer_id: str, topup_id: str) -> Payment | None:
        """The order the topup's «top up and pay» paid (`then_pay.order_id`, set by `charge_in`
        under the topup's lock), None until then or if the money was kept (spec 4.13)."""
        self._own(s)
        payments = self.payments

        def work() -> Payment | None:
            with self.ctx.transaction() as session:
                account = payments._account(session, customer_id)
                topup = session.get(Order, topup_id)
                if topup is None or topup.account_id != account.id or topup.kind != "topup":
                    raise NotFound("Пополнение не найдено.")
                order_id = (topup.then_pay or {}).get("order_id")
                if topup.then_pay_state != DONE or order_id is None:
                    return None
                return payments._payment_in(session, session.get(Order, order_id))

        return await payments._run(work)

    # --- «top up and pay» --------------------------------------------------------------------

    async def run_then_pay(self, s: ShopScope, topup_id: str) -> None:
        """Pays the order of a credited «top up and pay» topup, once (spec 4.13).

        The order is priced again from its inputs; only the same result, an available order
        and enough money pay it, with the request key `then_pay:<topup id>`. Otherwise the
        money stays on the balance and the customer is told once to place the order again. A
        temporary failure leaves it due for the next settlement or worker pass.
        """
        self._own(s)
        await self._pay_due(s, topup_id)
        await self._notify(s, topup_id)

    async def _pay_due(self, s: ShopScope, topup_id: str) -> None:
        payments = self.payments
        due = await payments._run(self._due, topup_id)
        if due is None:
            return
        customer_id, request = due
        loaded = (await self.ctx.settings()).settings
        sales: SalesStatus = await self.ctx.port("storefront").status(s)
        try:
            quote = await self.ctx.port("catalog").quote(s, customer_id, request)
        except DomainError:
            quote = None
        decision = await payments._run(self._decide, topup_id, quote, sales)
        if not isinstance(decision, ThenPay) or quote is None:
            return
        try:
            await payments._run(
                self._place,
                customer_id,
                quote.id,
                decision.request_key,
                sales,
                loaded.referrals.bonus_cap,
                topup_id,
            )
        except DomainError as error:
            await payments._run(self._keep, topup_id, error.code)

    async def run_due(self, s: ShopScope, limit: int = 20) -> int:
        """The recovery pass: «top up and pay» left due or untold by any path (spec 4.13).

        A topup credited outside a settlement of the ports (provider polling of the old
        recovery, the old webhook route) is due with nobody to run it; a crash leaves one due
        too. The standalone worker runs this pass every tick (`StandaloneJobs.run_due`). Each
        order is paid at most once (`then_pay:<id>`), each customer told once (the outbox key).
        Returns how many topups were handled; a failure of one leaves it for the next pass.
        """
        self._own(s)
        ids = await self.payments._run(self._open_then_pay, limit)
        handled = 0
        for topup_id in ids:
            try:
                await self.run_then_pay(s, topup_id)
            except TemporaryFailure:
                continue
            except Exception as error:  # one broken topup must not stop the others
                log.error(
                    "operation=then_pay topup_id=%s error_type=%s", topup_id, type(error).__name__
                )
                continue
            handled += 1
        return handled

    async def _notify(self, s: ShopScope, topup_id: str) -> None:
        """Tells the customer once that the order was not placed and the money is on the
        balance (`then_pay_failed`, spec 4.13); then the state is kept."""
        untold = await self.payments._run(self._untold, topup_id)
        if untold is None:
            return
        customer_id, amount_kop = untold
        overrides = (await self.ctx.settings()).settings.texts.overrides
        text = render(KEPT_TEXT, {"amount": rubles_text(amount_kop)}, overrides)
        await self.ctx.port("outbox").to_customer(
            s, customer_id, Outgoing(text=text), f"then_pay_kept:{topup_id}"
        )
        await self.payments._run(self._told, topup_id)

    # --- provider events and owner actions ---------------------------------------------------

    async def provider_event(
        self, s: ShopScope, payment_id: str, kind: str, ref: str, amount_kop: int
    ) -> ManualReview | None:
        """A provider refund, dispute or won dispute of a topup (spec 4.13, 4.14).

        The event row is written first; the reversal capped by the balance, the shortfall and
        the referral reversals only when it is new. A dispute after a won one writes nothing and
        goes to the operations queue as `manual_review`.
        """
        self._own(s)
        if kind not in ("refund", "dispute", "dispute_won"):
            raise ValueError(f"unknown provider event {kind!r}")
        return await self.payments._run(self._provider_event, payment_id, kind, ref, amount_kop)

    async def refund_to_balance(
        self, s: ShopScope, payment_id: str, amount_kop: int, refund_id: str, actor: str | None
    ) -> None:
        """The owner refunds part of a balance payment to whoever was charged (spec 4.13)."""
        self._own(s)
        await self.payments._run(self._refund, payment_id, amount_kop, refund_id, actor)

    async def adjust(
        self,
        s: ShopScope,
        customer_id: str,
        delta_kop: int,
        comment: str,
        ref: str,
        actor: str | None,
    ) -> None:
        """The owner changes a balance by hand, with a comment; `ref` is the request id."""
        self._own(s)
        await self.payments._run(self._adjust, customer_id, delta_kop, comment, ref, actor)

    async def shortfall(self, s: ShopScope, payment_id: str) -> int:
        """`balance_shortfall_kop` of a topup, as the owner sees it (spec 4.13)."""
        self._own(s)

        def work() -> int:
            with self.ctx.transaction() as session:
                order = session.get(Order, payment_id)
                if order is None or order.kind != "topup":
                    raise NotFound("Пополнение не найдено.")
                return order.balance_shortfall_kop

        return await self.payments._run(work)

    # --- worker thread -------------------------------------------------------------------------

    def _topup_by_key(self, customer_id: str, request_key: str) -> Payment | None:
        with self.ctx.transaction() as session:
            account = self.payments._account(session, customer_id)
            return self._topup_by_key_in(session, account, request_key)

    def _topup_by_key_in(self, session: Session, account: Account, request_key: str):
        order = session.scalar(
            select(Order).where(
                Order.account_id == account.id, Order.idempotency_key == request_key
            )
        )
        if order is None:
            return None
        if order.kind != "topup":
            raise Conflict("Ключ операции уже использован.", "key_conflict")
        return self.payments._payment_in(session, order)

    def _open_topup(
        self, customer_id: str, request: TopupRequest, plan: Any, provider: str, context: str
    ) -> Payment:
        payments, engine = self.payments, self.payments.engine()
        now = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            account = payments._account(session, customer_id, lock=True)
            known = self._topup_by_key_in(session, account, request.request_key)
            if known is not None:
                return known
            then_pay = None
            if request.then_pay_quote_id is not None:
                stored = self.ctx.port("catalog").stored_quote_in(
                    session, customer_id, request.then_pay_quote_id
                )
                quote = stored.quote
                if quote.expires_at <= now:
                    raise Stale("Расчёт устарел. Рассчитайте цену ещё раз.", "quote_expired")
                if quote.kind == "downgrade" or quote.total_kop <= 0:
                    raise Conflict("Этот заказ не требует оплаты.", "nothing_to_pay")
                then_pay = {"quote": quote_to_json(quote), "promo_code": stored.promo_code}
                for topup_id in superseded_then_pay(pending_topups_in(session, account.id)):
                    cancel_topup_in(session, topup_id)
            documents = self.ctx.port("legal").current_in(session)
            terms = documents.terms if documents is not None else None
            saved = None
            if terms is not None:
                saved = {
                    "id": terms.id,
                    "version": terms.version,
                    "template_version": terms.template_version,
                    "conditions_hash": terms.conditions_hash,
                }
            row = Quote(
                account_id=account.id,
                subscription_id=None,
                snapshot={
                    "action": "topup",
                    "total": str(rubles(plan.credit_kop)),
                    "currency": "RUB",
                    "credit_kop": plan.credit_kop,
                    SNAPSHOT_KEY: {"terms": saved},
                },
                expires_at=now,
            )
            session.add(row)
            session.flush()
            prefix = engine.runtime_policy.scope.order_prefix if engine.scoped_payments else ""
            order = Order(
                id=prefix + uid(),
                account_id=account.id,
                quote_id=row.id,
                idempotency_key=request.request_key,
                status="awaiting_payment",
                amount=rubles(plan.credit_kop),
                currency="RUB",
                source="bot",
                environment=payments.environment(),
                created_at=now,
                kind="topup",
                then_pay=then_pay,
                then_pay_state=WAITING if then_pay is not None else None,
            )
            session.add(order)
            session.flush()
            stars = provider == STARS
            session.add(
                Checkout(
                    id=order.id,
                    provider=provider,
                    context=context,
                    amount_minor=plan.credit_kop,
                    currency="RUB",
                    provider_amount=plan.amount_stars if stars else None,
                    provider_currency="XTR" if stars else None,
                    # Stars: the core sends the invoice; a link: `request_invoice` makes it.
                    state="pending" if stars else "prepared",
                    next_attempt=now + timedelta(minutes=2),
                    created_at=now,
                )
            )
            session.flush()
            return payments._payment_in(session, order)

    def _place(
        self,
        customer_id: str,
        quote_id: str,
        request_key: str,
        sales: SalesStatus,
        bonus_cap: Decimal,
        paying_topup_id: str | None = None,
    ) -> Settlement:
        """An order paid from the balance through the engine's `create_order` (`charge_in`)."""
        payments = self.payments
        now = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            account = payments._account(session, customer_id)
            placed = session.scalar(
                select(Order).where(
                    Order.account_id == account.id, Order.idempotency_key == request_key
                )
            )
            if placed is not None:
                if placed.quote_id != quote_id:
                    raise Conflict("Ключ операции уже использован.", "key_conflict")
                return payments._settlement(placed.id, repeated=True)
            quote = payments._quote_in(session, account, quote_id, now)
            stored = self.ctx.port("catalog").stored_quote_in(session, customer_id, quote_id)
            action = quote.snapshot.get("action")
            if action == "downgrade" or stored.quote.total_kop <= 0:
                raise Conflict("Этот заказ не требует оплаты.", "nothing_to_pay")
            self.ctx.port("subscriptions").check_can_buy_in(
                session, account, sales, new=action == "purchase"
            )
            account_id = account.id
            documents = self.ctx.port("legal").current_in(session)
        opening = BalanceOpening(
            at=now,
            quote_id=quote_id,
            total_kop=stored.quote.total_kop,
            bonus_kop=stored.quote.bonus_kop,
            bonus_cap=bonus_cap,
            paying_topup_id=paying_topup_id,
            terms=documents.terms if documents is not None else None,
        )
        with opening_balance(opening):
            order_id = payments.engine().create_order(
                account_id, quote_id, request_key, source="bot"
            )["id"]
        if not opening.charged:
            with self.ctx.transaction() as session:
                if session.get(Order, order_id).pay_method != "balance":
                    raise Conflict("Этот расчёт уже оплачивается счётом.", "quote_in_use")
        return payments._settlement(order_id, repeated=not opening.charged)

    def _open_then_pay(self, limit: int) -> list[str]:
        with self.ctx.transaction() as session:
            return list(
                session.scalars(
                    select(Order.id)
                    .where(Order.then_pay_state.in_(OPEN_THEN_PAY))
                    .order_by(Order.created_at, Order.id)
                    .limit(max(1, min(limit, 100)))
                )
            )

    def _untold(self, topup_id: str) -> tuple[str, int] | None:
        with self.ctx.transaction() as session:
            order = session.get(Order, topup_id)
            if order is None or order.then_pay_state != NOTIFY:
                return None
            return str(order.account_id), kop_exact(order.amount)

    def _told(self, topup_id: str) -> None:
        with self.ctx.transaction() as session:
            order = session.scalar(select(Order).where(Order.id == topup_id).with_for_update())
            if order.then_pay_state == NOTIFY:
                order.then_pay_state = KEPT

    def _due(self, topup_id: str) -> tuple[str, Any] | None:
        with self.ctx.transaction() as session:
            order = session.get(Order, topup_id)
            if order is None or order.then_pay_state != DUE:
                return None
            return str(order.account_id), quote_from_json(order.then_pay["quote"]).request

    def _locked_topup(self, session: Session, topup_id: str) -> tuple[Order, Account]:
        order = session.get(Order, topup_id)
        if order is None or order.kind != "topup":
            raise NotFound("Пополнение не найдено.")
        self.payments.engine()._lock_accounts_in(session, [order.account_id])
        order = session.scalar(
            select(Order)
            .where(Order.id == topup_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return order, session.get(Account, order.account_id, populate_existing=True)

    def _decide(self, topup_id: str, quote: Any, sales: SalesStatus) -> ThenPay | None:
        """`decide_then_pay` under the customer's lock; keeping the money ends `then_pay`."""
        with self.ctx.transaction() as session:
            order, account = self._locked_topup(session, topup_id)
            if order.then_pay_state != DUE:
                return None
            requote, available = None, False
            if quote is not None:
                stored = self.ctx.port("catalog").stored_quote_in(
                    session, str(account.id), quote.id
                )
                requote = Requote(quote.total_kop, quote.bonus_kop, stored.promo_code, quote.lines)
                try:
                    self.ctx.port("subscriptions").check_can_buy_in(
                        session, account, sales, new=quote.kind == "purchase"
                    )
                    available = True
                except DomainError:
                    available = False
            decision = decide_then_pay(
                topup_payment(order, "succeeded"),
                "pending",  # due is set only on pending -> succeeded
                balance_kop=account.balance_kop,
                bonus_balance_kop=bonus_available(account),
                requote=requote,
                order_available=available,
            )
            if isinstance(decision, ThenPay):
                return decision
            reason = decision.reason if decision is not None else "no_then_pay"
            order.then_pay_state, order.then_pay = NOTIFY, {**order.then_pay, "reason": reason}
            return None

    def _keep(self, topup_id: str, reason: str) -> None:
        with self.ctx.transaction() as session:
            order, _ = self._locked_topup(session, topup_id)
            if order.then_pay_state == DUE:
                order.then_pay_state, order.then_pay = NOTIFY, {**order.then_pay, "reason": reason}

    def _provider_event(
        self, payment_id: str, kind: str, ref: str, amount_kop: int
    ) -> ManualReview | None:
        from .jobs import record_manual_review

        now = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            order, account = self._locked_topup(session, payment_id)
            checkout = session.get(Checkout, payment_id)
            status = topup_status(order, checkout)
            events = refund_events_in(session, payment_id)
            recorded = {event.ref for event in events}
            topup = topup_payment(order, status)
            if kind == "dispute_won":
                self._won_in(session, order, topup, status, events, ref, now)
                return None
            if status not in ("succeeded", "refunded", "charged_back"):
                raise Conflict("Пополнение не оплачено.", "not_paid")
            if kind == "dispute":
                checked = dispute_ref(payment_id, ref, recorded)
                if isinstance(checked, ManualReview):
                    record_manual_review(session, checked, now)
                    return checked
            result = topup_reversal(
                topup,
                amount_kop,
                ref,
                kind=kind,  # type: ignore[arg-type]
                balance_kop=account.balance_kop,
                reversed_before_kop=refund_totals(events, payment_id).reversed_net_kop,
                recorded_refs=recorded,
            )
            if isinstance(result, ManualReview):
                record_manual_review(session, result, now)
                return result
            if result.event is None or not insert_event_in(session, result.event, now):
                return None  # a repeat: the event row is there (spec 4.14)
            write_balance_in(session, [result.entry], now)
            order.balance_shortfall_kop = result.balance_shortfall_kop
            refunded = refund_totals([*events, result.event], payment_id).refunded
            write_journal_in(
                session,
                reverse(
                    journal_entries_in(session, payment_id),
                    payment_id,
                    ref=ref,
                    refund_amount=amount_kop,
                    refunded_total=refunded,
                    payment_amount=topup.credit_kop,
                    event_is_new=True,
                ),
                now,
            )
            after = refund_status(
                status,
                kind,
                refunded=refunded,
                payment_amount=topup.credit_kop,  # type: ignore[arg-type]
            )
            if after != status:
                order.status = after
            return None

    def _won_in(
        self,
        session: Session,
        order: Order,
        topup: TopupPayment,
        status: PaymentStatus,
        events: list[RefundEvent],
        ref: str,
        at: datetime,
    ) -> None:
        """charged_back -> succeeded: what this dispute took comes back (owner, 01.12.2026)."""
        recorded = {event.ref for event in events}
        if won_ref(ref) in recorded:
            return
        dispute = next((e for e in events if e.ref == ref and e.kind == "dispute"), None)
        if status != "charged_back" or dispute is None:
            raise Conflict("Спора по этому пополнению нет.", "no_dispute")
        won = dispute_won(topup, dispute, recorded_refs=recorded)
        if won.event is None or not insert_event_in(session, won.event, at):
            return
        write_balance_in(session, [won.entry], at)
        order.balance_shortfall_kop = won.balance_shortfall_kop
        write_journal_in(
            session, restore_after_dispute(journal_entries_in(session, order.id), order.id, ref), at
        )
        order.status = CREDITED

    def _refund(self, payment_id: str, amount_kop: int, refund_id: str, actor: str | None) -> None:
        now = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            order = session.get(Order, payment_id)
            if order is None:
                raise NotFound("Платёж не найден.")
            if order.pay_method != "balance":
                raise Conflict("Возврат на баланс только у оплаты с баланса.", "not_balance")
            charged = charged_account_in(session, payment_id)
            self.payments.engine()._lock_accounts_in(session, [charged])
            order = session.scalar(
                select(Order)
                .where(Order.id == payment_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            recorded = session.scalars(
                select(BalanceLedger.ref).where(
                    BalanceLedger.payment_id == payment_id, BalanceLedger.kind == "refund"
                )
            )
            amount = kop_exact(order.amount)
            refund = balance_refund(
                BalancePayment(
                    id=order.id,
                    customer_id=str(charged),
                    amount_kop=amount,
                    status=balance_status(order),
                    refunded_kop=order.refunded_kop,
                ),
                amount_kop,
                refund_id,
                recorded_refs=[ref for ref in recorded if ref],
            )
            if refund.entry is None or not write_balance_in(session, [refund.entry], now):
                return
            order.refunded_kop = refund.refunded_kop
            _audit(
                session,
                REFUND_ACTION,
                order.id,
                "Возврат оплаты заказа на основной баланс.",
                {"amount_kop": amount_kop, "refund_id": refund_id, "actor": actor},
            )

    def _adjust(
        self, customer_id: str, delta_kop: int, comment: str, ref: str, actor: str | None
    ) -> None:
        now = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            account = self.payments._account(session, customer_id, lock=True)
            entry = owner_adjustment(
                customer_id=str(account.id),
                balance_kop=account.balance_kop,
                delta_kop=delta_kop,
                comment=comment,
                actor_id=actor,
                ref=ref,
            )
            if write_balance_in(session, [entry], now):
                _audit(
                    session,
                    ADJUSTMENT_ACTION,
                    str(account.id),
                    entry.comment or "",
                    {"amount_kop": delta_kop, "ref": ref, "actor": actor},
                )

    def _own(self, s: ShopScope) -> None:
        if s != self.ctx.scope:
            raise NotFound("Пользователь не найден.")


def charged_account_in(session: Session, payment_id: str) -> int:
    """Whose balance paid this order: the account of its `charge` row (spec 4.13, 4.4)."""
    charged = session.scalar(
        select(BalanceLedger.account_id).where(
            BalanceLedger.payment_id == payment_id, BalanceLedger.kind == "charge"
        )
    )
    if charged is None:
        raise NotFound("Платёж не найден.")
    return charged


def balance_status(order: Order) -> Literal["succeeded", "refunded"]:
    """A balance payment is refunded once the whole amount went back to the balance."""
    return "refunded" if order.refunded_kop >= kop_exact(order.amount) else "succeeded"


def then_pay_quote_id(order: Order) -> str | None:
    """`Payment.then_pay_quote_id` of a «top up and pay» topup."""
    then_pay: Mapping[str, Any] | None = order.then_pay
    return then_pay["quote"]["id"] if then_pay else None


def make(ctx: StandaloneContext) -> StandaloneBalance:
    """The `Balance` of the installation."""
    return StandaloneBalance(ctx)
