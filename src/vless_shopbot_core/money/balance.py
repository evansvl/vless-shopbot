"""Money rules of the main balance (spec 4.13; tables 3.3 balance_ledger and payments).

Pure functions over integer kopecks: no I/O, no clock, no ids. Each function validates one
operation and returns the rows to write. The port implementation then, in one transaction
(spec 4.13, 4.5):

- locks the customer row and re-reads `balance_kop` and `bonus_balance_kop`;
- writes the rows with `ON CONFLICT DO NOTHING` on their `key` (UNIQUE (payment_id, kind, ref)
  of balance_ledger, UNIQUE (payment_id, kind, bot_user_id, level) of bonus_ledger) and changes
  the balances and payment fields only for the rows actually inserted, so a repeated event
  changes nothing.

The main balance never goes negative (spec 3.3 balance_ledger: «баланс в минус не уходит»).
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from ..errors import Conflict, InsufficientFunds, InvalidInput, Stale
from ..look import stars as stars_text
from ..models import (
    BalanceEntryKind,
    LedgerEntry,
    LedgerPage,
    PaymentStatus,
    QuoteLine,
    TopupRequest,
)
from .bonuses import BonusEntry, bonus_cap_kop, check_transition, reserve
from .review import ManualReview
from .stars import MAX_INVOICE_STARS

THEN_PAY_PREFIX = "then_pay:"
HISTORY_PAGE_SIZE = 10  # spec 4.13: «по 10 на страницу, новые сверху»

# UNIQUE (payment_id, kind, ref) of spec 3.3 balance_ledger; NULL ref compares as "".
BalanceKey = tuple[str | None, str, str]

LedgerKind = BalanceEntryKind
WON_SUFFIX = ":won"

_SIGN: dict[str, int] = {
    "topup": 1,
    "charge": -1,
    "refund": 1,
    "reversal": -1,
    "dispute_won": 1,
    "adjustment": 0,
}


@dataclass(frozen=True)
class BalanceEntry:
    """One row of `balance_ledger` (spec 3.3): plus topup or refund, minus charge or reversal."""

    customer_id: str  # bot_user_id
    kind: LedgerKind
    amount_kop: int
    payment_id: str | None  # the topup or the order; None only for an adjustment
    ref: str | None = None  # refund id (refund), provider refund or dispute id (reversal)
    comment: str | None = None  # required for adjustment
    created_by: str | None = None  # author of an adjustment; None: system (credit_balance, 2.6)

    def __post_init__(self) -> None:
        if type(self.amount_kop) is not int or self.amount_kop == 0:
            raise ValueError("balance entry amount must be a non-zero int (CHECK amount_kop <> 0)")
        if self.kind not in _SIGN:
            raise ValueError(f"unknown balance entry kind {self.kind!r}")
        sign = _SIGN[self.kind]
        if sign and (self.amount_kop > 0) != (sign > 0):
            raise ValueError(f"{self.kind} entry has the wrong sign: {self.amount_kop}")
        if not self.customer_id:
            raise ValueError("balance entry needs customer_id")
        if self.kind == "adjustment":
            if self.payment_id is not None:
                raise ValueError("an adjustment belongs to no payment")
            if not (self.comment and self.comment.strip()):
                raise ValueError("an adjustment needs a comment (spec 3.3)")
        elif not self.payment_id:
            raise ValueError(f"{self.kind} entry needs payment_id")
        if self.kind in ("refund", "reversal", "dispute_won", "adjustment") and not self.ref:
            raise ValueError(f"{self.kind} entry needs ref")

    @property
    def key(self) -> BalanceKey:
        """Idempotency key: a repeated event produces the same key (spec 3.3 balance_ledger)."""
        return (self.payment_id, self.kind, self.ref or "")


def balance_of(entries: Iterable[BalanceEntry]) -> int:
    """`balance_kop` equals the sum of its journal (spec 3.3 balance_ledger)."""
    return sum(e.amount_kop for e in entries)


def unrecorded[E: (BalanceEntry, BonusEntry)](
    entries: Iterable[E], recorded: Iterable[tuple[object, ...]]
) -> tuple[E, ...]:
    """Rows that `ON CONFLICT DO NOTHING` would insert: keys not recorded and not repeated."""
    seen = set(recorded)
    fresh: list[E] = []
    for entry in entries:
        if entry.key not in seen:
            seen.add(entry.key)
            fresh.append(entry)
    return tuple(fresh)


# Topup


@dataclass(frozen=True)
class TopupPlan:
    """What a topup invoice asks and what its success credits (spec 4.13 «пополнение»).

    The topup `quote` is just the credited sum: no discounts, promo codes or bonuses apply
    (spec 3.3 payments CHECK), so the plan has no field for them.
    """

    method: Literal["merchant", "stars"]
    credit_kop: int
    amount_kop: int | None = None  # merchant invoice
    amount_stars: int | None = None  # stars invoice


def _rate_kop(stars_rate: Decimal) -> Fraction:
    rate = Fraction(stars_rate) * 100
    if rate <= 0:
        raise ValueError("stars rate must be positive")
    return rate


def merchant_topup_minimum_kop(min_payment_kop: int, merchant_min_kop: int = 0) -> int:
    """Smallest merchant topup: `min_payment_kop` (spec 4.13), and the method's own minimum."""
    return max(min_payment_kop, merchant_min_kop, 1)


def plan_topup(
    request: TopupRequest,
    *,
    balance_enabled: bool,
    min_payment_kop: int,
    merchant_min_kop: int = 0,
    stars_rate: Decimal | None = None,
) -> TopupPlan:
    """Checks a topup and prices its invoice (spec 4.13 «пополнение», 4.5, 8.4 `balance.enabled`).

    - balance off: no topups, even with leftovers («пополнять нельзя»);
    - merchant: from `min_payment_kop`, credited exactly as paid;
    - stars: «звёздами от 1 звезды по курсу»; the sum rounds up to whole stars and the credit is
      what those stars buy, rounded down to the kopeck, so it is never below the request; one
      invoice asks at most `MAX_INVOICE_STARS`.
    """
    if not balance_enabled:
        raise Conflict("Пополнение баланса сейчас недоступно.", "balance_disabled")
    if request.method == "merchant":
        minimum = merchant_topup_minimum_kop(min_payment_kop, merchant_min_kop)
        if request.amount_kop < minimum:
            raise InvalidInput(
                f"Минимальная сумма пополнения {minimum // 100} ₽.", "topup_below_minimum"
            )
        return TopupPlan("merchant", request.amount_kop, amount_kop=request.amount_kop)
    if request.method != "stars":
        raise InvalidInput("Такого способа пополнения нет.", "topup_method")
    if stars_rate is None:
        raise Conflict("Оплата звёздами сейчас недоступна.", "stars_unavailable")
    rate = _rate_kop(stars_rate)
    stars = max(1, math.ceil(request.amount_kop / rate))
    if stars > MAX_INVOICE_STARS:
        raise InvalidInput(
            f"Звёздами можно пополнить не больше, чем на {stars_text(MAX_INVOICE_STARS)} за раз.",
            "topup_stars_limit",
        )
    credit = int(stars * rate)  # floor: stars * rate >= amount, so credit >= amount
    return TopupPlan("stars", credit, amount_stars=stars)


def topup_and_pay_amount(
    shortfall_kop: int,
    method: Literal["merchant", "stars"],
    *,
    min_payment_kop: int,
    merchant_min_kop: int = 0,
) -> int:
    """Sum of «Пополнить на N ₽ и оплатить»: the shortfall, not below the method minimum.

    Spec 4.13: «платёж topup на недостающую сумму (не меньше минимума способа)». Stars round up
    to a whole star in `plan_topup`.
    """
    if shortfall_kop <= 0:
        raise ValueError("nothing to top up")
    if method == "merchant":
        return max(shortfall_kop, merchant_topup_minimum_kop(min_payment_kop, merchant_min_kop))
    return shortfall_kop


QuoteResult = tuple[int, int, str | None, tuple[QuoteLine, ...]]


@dataclass(frozen=True)
class ThenPaySnapshot:
    """`payments.then_pay`: the order quote paid from the balance after the topup (spec 3.3).

    Holds the whole result of the quote (spec 3.3 payments.quote: «база, скидки, бонусы,
    суммы»), not only the total, so a requote matches only when nothing in the price changed.
    """

    quote_id: str
    total_kop: int  # charged from the main balance
    bonus_kop: int = 0  # bonuses spent in the same operation
    promo_code_id: str | None = None
    lines: tuple[QuoteLine, ...] = ()  # base, discounts, promo, welcome, bonus (Quote.lines)

    def __post_init__(self) -> None:
        if self.total_kop <= 0 or self.bonus_kop < 0:
            raise ValueError("then_pay needs a positive total and non-negative bonuses")

    @property
    def result(self) -> QuoteResult:
        return (self.total_kop, self.bonus_kop, self.promo_code_id, self.lines)


@dataclass(frozen=True)
class TopupPayment:
    """A topup payment as the money rules see it (spec 3.3 payments, kind topup)."""

    id: str
    customer_id: str
    status: PaymentStatus
    credit_kop: int  # what success credits: the topup quote
    then_pay: ThenPaySnapshot | None = None
    balance_shortfall_kop: int = 0

    def __post_init__(self) -> None:
        if self.credit_kop <= 0 or self.balance_shortfall_kop < 0:
            raise ValueError("topup credit must be positive and shortfall non-negative")


def superseded_then_pay(topups: Iterable[TopupPayment]) -> tuple[str, ...]:
    """Ids to cancel when a new «top up and pay» opens (spec 4.13).

    «новое такое пополнение отменяет прежнее ожидающее с `then_pay`». Plain topups stay.
    """
    return tuple(t.id for t in topups if t.status == "pending" and t.then_pay is not None)


@dataclass(frozen=True)
class Requote:
    """The order recomputed from the snapshot inputs at topup success (spec 4.13)."""

    total_kop: int
    bonus_kop: int = 0
    promo_code_id: str | None = None
    lines: tuple[QuoteLine, ...] = ()

    @property
    def result(self) -> QuoteResult:
        return (self.total_kop, self.bonus_kop, self.promo_code_id, self.lines)


@dataclass(frozen=True)
class ThenPay:
    """Pay the order now: a balance payment with this request key and its charge (spec 4.13)."""

    request_key: str
    quote_id: str
    total_kop: int
    bonus_kop: int


KeepReason = Literal[
    "late_success", "order_unavailable", "price_changed", "insufficient_balance", "bonus_changed"
]


@dataclass(frozen=True)
class KeepOnBalance:
    """The money stays on the balance; the bot says the order must be placed again (spec 4.13)."""

    reason: KeepReason


def then_pay_request_key(topup_id: str) -> str:
    """`request_key` of the balance payment made from `then_pay`; one per topup (spec 3.3)."""
    return f"{THEN_PAY_PREFIX}{topup_id}"


def decide_then_pay(
    topup: TopupPayment,
    prev_status: PaymentStatus,
    *,
    balance_kop: int,
    bonus_balance_kop: int,
    requote: Requote | None,
    order_available: bool,
) -> ThenPay | KeepOnBalance | None:
    """Whether `then_pay` runs (spec 4.13 «пополнить и оплатить»).

    Only on pending -> succeeded, when the whole requote result (total, bonuses, promo code,
    every line of discounts) equals the snapshot («итог совпал со снимком»), the order is still
    available (tariff active, limits, rules 4.4) and the balance covers it. `balance_kop` is the
    balance after the topup credit. A late success of a cancelled or failed topup keeps the
    money on the balance. A topup still pending after the order was paid another way was
    cancelled by that payment (`charge_order`), so its success is late too. None: the topup has
    no `then_pay`.
    """
    snapshot = topup.then_pay
    if snapshot is None:
        return None
    if prev_status != "pending":
        return KeepOnBalance("late_success")
    if requote is None or not order_available:
        return KeepOnBalance("order_unavailable")
    if requote.result != snapshot.result:
        return KeepOnBalance("price_changed")
    if balance_kop < snapshot.total_kop:
        return KeepOnBalance("insufficient_balance")
    if snapshot.bonus_kop and bonus_balance_kop < snapshot.bonus_kop:
        return KeepOnBalance("bonus_changed")
    return ThenPay(
        then_pay_request_key(topup.id), snapshot.quote_id, snapshot.total_kop, snapshot.bonus_kop
    )


@dataclass(frozen=True)
class TopupSettlement:
    """Rows of a topup success and what to do with `then_pay` (spec 4.13, 4.5)."""

    entries: tuple[BalanceEntry, ...]
    then_pay: ThenPay | KeepOnBalance | None = None


def settle_topup(
    topup: TopupPayment,
    *,
    balance_kop: int,
    bonus_balance_kop: int,
    requote: Requote | None = None,
    order_available: bool = False,
) -> TopupSettlement:
    """A confirmed topup payment: credit once, then decide `then_pay` (spec 4.13, 4.5).

    `topup.status` is the status before this confirmation. pending, cancelled and failed write
    the `topup` row («при успехе запись `topup` и рост баланса в одной транзакции с успехом
    платежа»); an already succeeded topup is a repeat and writes nothing, so `then_pay` runs at
    most once. charged_back -> succeeded (dispute won) writes nothing here: `dispute_won` returns
    what the dispute took. A topup creates no subscription.
    """
    prev = topup.status
    if prev in ("succeeded", "refunded"):
        return TopupSettlement(())
    check_transition(prev, "succeeded")
    if prev == "charged_back":
        return TopupSettlement(())
    entry = BalanceEntry(topup.customer_id, "topup", topup.credit_kop, topup.id)
    decision = decide_then_pay(
        topup,
        prev,
        balance_kop=balance_kop + topup.credit_kop,
        bonus_balance_kop=bonus_balance_kop,
        requote=requote,
        order_available=order_available,
    )
    return TopupSettlement((entry,), decision)


def pending_then_pay(
    topups: Iterable[TopupPayment], customer_id: str, paying_topup_id: str | None = None
) -> tuple[str, ...]:
    """Pending «top up and pay» topups of this customer that a balance payment cancels.

    `paying_topup_id` is the topup whose own `then_pay` makes this payment: it is never
    cancelled by it, even if the caller still sees it pending.

    Like a new invoice cancels the previous one (spec 4.5 «pending → cancelled, замена»): once
    the customer pays from the balance, an older `then_pay` must not charge a second order.
    Its late success then keeps the money on the balance (cancelled -> succeeded, 4.13).
    """
    return tuple(
        t.id
        for t in topups
        if t.customer_id == customer_id
        and t.status == "pending"
        and t.then_pay is not None
        and t.id != paying_topup_id
    )


# Paying an order


Route = Literal["redeem", "balance", "topup_and_pay", "invoice"]


@dataclass(frozen=True)
class PaymentRoute:
    """How the bot offers to pay an order (spec 4.13)."""

    route: Route
    shortfall_kop: int = 0  # only topup_and_pay


def payment_route(total_kop: int, balance_kop: int, *, balance_enabled: bool) -> PaymentRoute:
    """Which way an order is paid (spec 4.13).

    - total 0 (bonuses covered it or nothing to pay): no invoice, `Payments.redeem` (4.5);
    - balance on: only from the balance; short of it «Пополнить на N ₽ и оплатить»;
    - balance off with leftovers: «Заказ оплачивается с баланса, если остатка хватает, иначе
      отдельным счётом».
    """
    if total_kop < 0 or balance_kop < 0:
        raise ValueError("amounts must not be negative")
    if total_kop == 0:
        return PaymentRoute("redeem")
    if balance_kop >= total_kop:
        return PaymentRoute("balance")
    if balance_enabled:
        return PaymentRoute("topup_and_pay", total_kop - balance_kop)
    return PaymentRoute("invoice")


@dataclass(frozen=True)
class Charge:
    """Rows of an order paid from the balance: `charge` and the bonus `spend` (spec 4.13)."""

    entry: BalanceEntry
    bonus: BonusEntry | None
    cancel_topups: tuple[str, ...] = ()  # pending then_pay topups to cancel in the same operation


def charge_order(
    *,
    customer_id: str,
    payment_id: str,
    balance_kop: int,
    bonus_balance_kop: int,
    total_kop: int,
    bonus_kop: int,
    bonus_cap: Decimal | int,
    pending_topups: Iterable[TopupPayment],
    paying_topup_id: str | None,
) -> Charge:
    """An order paid from the main balance (spec 4.13 «оплата заказа», 4.5).

    `total_kop` is the quote total after bonuses: «списывается ровно итог расчёта», no minimum,
    no zeroing. Bonuses follow `bonus_cap` of the sum after discounts (total + bonuses) and are
    spent in the same operation. Short of balance: `InsufficientFunds` with the shortfall, for
    the «Пополнить на N ₽ и оплатить» button. The payment itself is created succeeded.
    `pending_topups` are the customer's topups: the pending ones with `then_pay` are cancelled
    in the same operation (`pending_then_pay`), so a late success never pays a second order.
    `paying_topup_id` is the topup in the `then_pay` path (None for a direct payment): it is
    excluded from the cancellation.
    """
    if total_kop <= 0:
        raise ValueError("a zero total is paid by Payments.redeem, not from the balance (4.5)")
    if bonus_kop < 0 or balance_kop < 0:
        raise ValueError("amounts must not be negative")
    if bonus_kop > bonus_cap_kop(total_kop + bonus_kop, bonus_cap):
        raise Stale(code="quote_changed")
    if balance_kop < total_kop:
        raise InsufficientFunds(total_kop - balance_kop)
    bonus = reserve(customer_id, payment_id, bonus_balance_kop, bonus_kop)
    entry = BalanceEntry(customer_id, "charge", -total_kop, payment_id)
    return Charge(entry, bonus, pending_then_pay(pending_topups, customer_id, paying_topup_id))


# Refunds, reversals, adjustments


@dataclass(frozen=True)
class BalancePayment:
    """An order paid from the balance (spec 3.3 payments, method balance)."""

    id: str
    customer_id: str  # whose balance the `charge` came from
    amount_kop: int
    status: PaymentStatus
    refunded_kop: int = 0

    def __post_init__(self) -> None:
        if self.amount_kop <= 0 or not 0 <= self.refunded_kop <= self.amount_kop:
            raise ValueError("balance payment needs 0 <= refunded_kop <= amount_kop, amount > 0")


@dataclass(frozen=True)
class Refund:
    """A balance refund: the row and the payment fields after it (spec 4.13)."""

    entry: BalanceEntry | None  # None: this refund id was already recorded
    refunded_kop: int
    status: PaymentStatus


def balance_refund(
    payment: BalancePayment,
    amount_kop: int,
    refund_id: str,
    *,
    recorded_refs: Iterable[str] = (),
) -> Refund:
    """Owner's refund of an order paid from the balance back to the balance (spec 4.13).

    «сумма не больше оплаченного за вычетом `refunded_kop`, запись `refund` с id возврата тому,
    с чьего баланса был `charge`, `refunded_kop` растёт, платёж становится refunded при полном
    возврате». `recorded_refs` are the refund ids already written for this payment: a repeat
    returns no row and the payment unchanged. The subscription term is not touched (4.4).
    """
    if refund_id in set(recorded_refs):
        return Refund(None, payment.refunded_kop, payment.status)
    if payment.status != "succeeded":
        raise Conflict("Этот платёж уже возвращён или не проведён.", "not_refundable")
    if amount_kop <= 0:
        raise InvalidInput("Сумма возврата должна быть больше нуля.", "refund_amount")
    left = payment.amount_kop - payment.refunded_kop
    if amount_kop > left:
        raise InvalidInput(f"Вернуть можно не больше {left / 100:.2f} ₽.", "refund_too_large")
    refunded = payment.refunded_kop + amount_kop
    entry = BalanceEntry(payment.customer_id, "refund", amount_kop, payment.id, ref=refund_id)
    return Refund(entry, refunded, "refunded" if refunded == payment.amount_kop else "succeeded")


RefundEventKind = Literal["refund", "dispute", "dispute_won"]


@dataclass(frozen=True)
class RefundEvent:
    """A processed provider event of a topup: one row of `payment_refund_events`.

    UNIQUE (payment_id, ref). The caller writes it in the same transaction as the reversal row
    and the shortfall, so a repeat is recognised even when the balance was 0 and no ledger row
    was written («Нулевые записи не пишутся», spec 3.3). All amounts are non-negative and the
    sign comes from `kind`: refund and dispute take `reversed_kop` from the balance and add
    `shortfall_kop`; dispute_won gives both back. `amount_kop` is what the provider reported
    (for dispute_won, the amount of its dispute).
    """

    payment_id: str
    ref: str
    kind: RefundEventKind
    amount_kop: int
    reversed_kop: int
    shortfall_kop: int

    def __post_init__(self) -> None:
        if self.kind not in ("refund", "dispute", "dispute_won"):
            raise ValueError(f"unknown refund event kind {self.kind!r}")
        if not self.payment_id or not self.ref:
            raise ValueError("refund event needs payment_id and ref")
        if self.amount_kop <= 0 or self.reversed_kop < 0 or self.shortfall_kop < 0:
            raise ValueError("refund event amounts: amount > 0, reversed and shortfall >= 0")
        if self.reversed_kop + self.shortfall_kop > self.amount_kop:
            raise ValueError("refund event cannot move more than its amount")
        if (self.kind == "dispute_won") != self.ref.endswith(WON_SUFFIX):
            raise ValueError("only a dispute_won event has the :won ref")

    @property
    def key(self) -> tuple[str, str]:
        return (self.payment_id, self.ref)

    @property
    def sign(self) -> int:
        """+1 when the event takes from the balance, -1 when it gives back."""
        return -1 if self.kind == "dispute_won" else 1


@dataclass(frozen=True)
class Reversal:
    """A provider refund or dispute of a topup (spec 4.13 «возврат денег на карту», «спор»).

    `reversed_kop + shortfall_kop + ignored_kop == amount`. `ignored_kop` is the part above
    what is left of the topup after earlier reversals and shortfalls: a dispute after a refund
    takes the same money twice at the provider but the balance owes it once.
    """

    entry: BalanceEntry | None  # None: nothing to take or a repeat
    event: RefundEvent | None  # None only for a repeat
    reversed_kop: int
    shortfall_kop: int
    ignored_kop: int
    balance_shortfall_kop: int  # payments.balance_shortfall_kop after this event


def topup_reversal(
    topup: TopupPayment,
    amount_kop: int,
    ref: str,
    *,
    kind: Literal["refund", "dispute"],
    balance_kop: int,
    reversed_before_kop: int,
    recorded_refs: Iterable[str],
) -> Reversal | ManualReview:
    """Reversal of a topup capped by the balance, the rest is shortfall (spec 4.13, 3.3).

    «система пишет `reversal` с id возврата на сумму, но не больше остатка баланса; если деньги
    на балансе уже потрачены, недостача пишется в `payments.balance_shortfall_kop`». A partial
    refund and a later dispute have different refs and give different rows.
    `reversed_before_kop` is the net of earlier rows of this topup: reversal amounts minus
    `dispute_won` amounts. `recorded_refs` are the refs of the `RefundEvent`s already written
    for this topup, including those that wrote no ledger row. A dispute with an id whose
    `<id>:won` is recorded gives `ManualReview` and writes nothing.
    """
    if topup.status not in ("succeeded", "refunded", "charged_back"):
        raise ValueError("only a topup that was paid can be reversed")
    if amount_kop <= 0 or balance_kop < 0 or reversed_before_kop < 0:
        raise ValueError("reversal amount must be positive, balances non-negative")
    if not ref or ref.endswith(WON_SUFFIX):
        raise ValueError("reversal needs the provider refund or dispute id")
    recorded = set(recorded_refs)
    if kind == "dispute" and won_ref(ref) in recorded:
        return ManualReview(topup.id, ref, "dispute_after_win")
    if ref in recorded:
        return Reversal(None, None, 0, 0, 0, topup.balance_shortfall_kop)
    open_kop = max(0, topup.credit_kop - reversed_before_kop - topup.balance_shortfall_kop)
    claim = min(amount_kop, open_kop)
    taken = min(claim, balance_kop)
    shortfall = claim - taken
    entry = None
    if taken:
        entry = BalanceEntry(topup.customer_id, "reversal", -taken, topup.id, ref=ref)
    event = RefundEvent(topup.id, ref, kind, amount_kop, taken, shortfall)
    return Reversal(
        entry, event, taken, shortfall, amount_kop - claim, topup.balance_shortfall_kop + shortfall
    )


@dataclass(frozen=True)
class DisputeWon:
    """A won dispute of a topup: what it gives back (owner's decision of 01.12.2026)."""

    entry: BalanceEntry | None  # None: the dispute took nothing from the balance, or a repeat
    event: RefundEvent | None  # None: a repeat or no recorded dispute
    balance_shortfall_kop: int  # payments.balance_shortfall_kop after this event


def won_ref(dispute_ref: str) -> str:
    """Ref of the won event of a dispute in `payment_refund_events`."""
    return f"{dispute_ref}{WON_SUFFIX}"


def dispute_won(
    topup: TopupPayment,
    dispute: RefundEvent | None,
    *,
    recorded_refs: Iterable[str],
) -> DisputeWon:
    """charged_back -> succeeded of a topup: return everything the dispute took.

    Owner's decision of 01.12.2026 (spec 4.13 «спор пополнения», 4.5 «спор выигран»): a
    `dispute_won` row with the dispute ref gives back exactly the dispute's `reversed_kop`, and
    `balance_shortfall_kop` drops by its `shortfall_kop`. The won event has kind dispute_won,
    ref `<dispute ref>:won` and the dispute's amounts. Only a dispute event of this topup in
    status charged_back is won; a provider refund never is. No recorded dispute (`dispute`
    None) or a repeat: nothing. `then_pay` is not touched.
    """
    nothing = DisputeWon(None, None, topup.balance_shortfall_kop)
    if dispute is None:
        return nothing
    if dispute.kind != "dispute" or dispute.payment_id != topup.id:
        raise ValueError("only a dispute of this topup can be won")
    ref = won_ref(dispute.ref)
    if ref in set(recorded_refs):
        return nothing  # a repeat, also after the topup is succeeded again
    if topup.status != "charged_back":
        raise ValueError("only a charged_back topup wins a dispute (spec 4.5)")
    shortfall = topup.balance_shortfall_kop - dispute.shortfall_kop
    if shortfall < 0:
        raise ValueError("the topup shortfall is below the dispute's")
    entry = None
    if dispute.reversed_kop:
        entry = BalanceEntry(
            topup.customer_id, "dispute_won", dispute.reversed_kop, topup.id, ref=dispute.ref
        )
    event = RefundEvent(
        topup.id,
        ref,
        "dispute_won",
        dispute.amount_kop,
        dispute.reversed_kop,
        dispute.shortfall_kop,
    )
    return DisputeWon(entry, event, shortfall)


def owner_adjustment(
    *,
    customer_id: str,
    balance_kop: int,
    delta_kop: int,
    comment: str,
    actor_id: str | None,
    ref: str,
) -> BalanceEntry:
    """Owner's manual change of the balance with a comment (spec 4.13 «ручная правка»).

    The balance never goes below zero (spec 3.3). `ref` is the request id: the row has no
    payment, so the DB key (payment_id, kind, ref) does not cover it and the API idempotency
    request must; the same ref still gives the same `key`. The caller writes `audit_log`.
    `actor_id` None is a system adjustment, such as the `credit_balance` transfer (plan 2.6).
    """
    if not comment or not comment.strip():
        raise InvalidInput("Укажите комментарий к правке баланса.", "comment_required")
    if delta_kop == 0:
        raise InvalidInput("Сумма правки не может быть нулевой.", "adjustment_zero")
    if balance_kop + delta_kop < 0:
        raise InsufficientFunds(-(balance_kop + delta_kop))
    return BalanceEntry(
        customer_id,
        "adjustment",
        delta_kop,
        None,
        ref=ref,
        comment=comment.strip(),
        created_by=actor_id,
    )


# History


# Tie-break at equal `created_at` (one transaction writes a charge and its bonus spend): the
# balance row comes before the bonus row, newest first, then the larger id first.
_ACCOUNT_RANK = {"bonus": 0, "balance": 1}


def _order(entry: LedgerEntry) -> tuple[datetime, int, int, str]:
    return (entry.created_at, _ACCOUNT_RANK[entry.account], len(entry.id), entry.id)


def _cursor(entry: LedgerEntry) -> str:
    return f"{entry.created_at.isoformat()}|{entry.account}|{entry.id}"


def _parse_cursor(cursor: str) -> tuple[datetime, int, int, str]:
    try:
        at, account, entry_id = cursor.split("|", 2)
        moment = datetime.fromisoformat(at)
        if moment.tzinfo is None or account not in _ACCOUNT_RANK or not entry_id:
            raise ValueError(cursor)
    except ValueError:
        raise InvalidInput("Неверная страница истории.", "bad_cursor") from None
    return (moment, _ACCOUNT_RANK[account], len(entry_id), entry_id)


def history_page(
    entries: Iterable[LedgerEntry], cursor: str | None = None, limit: int = HISTORY_PAGE_SIZE
) -> LedgerPage:
    """«История операций»: balance and bonus rows merged, newest first, by pages (spec 4.13).

    Order: `created_at` descending; at equal time the balance row before the bonus row (a charge
    above its bonus spend), then the larger id first (numeric ids compare by length first). The cursor is the position of the last row shown; the next page starts after it.
    """
    if limit <= 0:
        raise ValueError("limit must be positive")
    ordered = sorted(entries, key=_order, reverse=True)
    if cursor is not None:
        after = _parse_cursor(cursor)
        ordered = [e for e in ordered if _order(e) < after]
    page = tuple(ordered[:limit])
    more = len(ordered) > limit
    return LedgerPage(page, _cursor(page[-1]) if more else None)


# Refund events of one payment


@dataclass(frozen=True)
class RefundTotals:
    """What the recorded refund and dispute events of a payment add up to (spec 4.13, 4.14)."""

    reversed_net_kop: int  # taken from the balance by reversals, minus what won disputes returned
    refunded: int  # refund and dispute amounts, without disputes won since; the payment's unit


def refund_totals(events: Iterable[RefundEvent], payment_id: str) -> RefundTotals:
    """Totals over `payment_refund_events` of one payment (spec 3.3).

    `reversed_net_kop` is `reversed_before_kop` of `topup_reversal`. `refunded` is
    `refunded_total` of `referrals.reverse` (before adding a new event): a dispute that was won
    no longer counts, as `restore_after_dispute` gave back what it reversed.
    """
    own = [e for e in events if e.payment_id == payment_id]
    won = {e.ref for e in own if e.kind == "dispute_won"}
    reversed_net = sum(-e.reversed_kop if e.kind == "dispute_won" else e.reversed_kop for e in own)
    refunded = sum(
        e.amount_kop for e in own if e.kind != "dispute_won" and won_ref(e.ref) not in won
    )
    return RefundTotals(reversed_net, refunded)


def refund_status(
    status: PaymentStatus,
    kind: Literal["refund", "dispute"],
    *,
    refunded: int,
    payment_amount: int,
) -> PaymentStatus:
    """The payment status after a refund or dispute event (spec 4.5).

    A dispute makes a succeeded or refunded payment charged_back. A refund makes a succeeded
    payment refunded once the refunds reach the whole amount; a partial refund keeps it
    succeeded. Anything else leaves the status as it is.
    """
    if payment_amount <= 0 or refunded < 0:
        raise ValueError("payment amount is positive, refunds are not negative")
    if kind == "dispute":
        return "charged_back" if status in ("succeeded", "refunded") else status
    if status == "succeeded" and refunded >= payment_amount:
        return "refunded"
    return status


def stars_topup_max_kop(stars_rate: Decimal) -> int:
    """The largest sum one Telegram invoice of `MAX_INVOICE_STARS` stars tops up: a kopeck
    more needs one star more (`plan_topup` refuses it)."""
    return math.floor(MAX_INVOICE_STARS * _rate_kop(stars_rate))


def stars_for_kop(amount_kop: int, stars_rate: Decimal) -> int:
    """Stars for a ruble amount at the team's rate: rounded up, at least one (spec 4.5).

    «Итог делится на курс и округляется вверх до целой звезды, счёт не меньше 1 звезды».
    """
    if type(amount_kop) is not int or amount_kop <= 0:
        raise ValueError("a stars invoice needs a positive amount of kopecks")
    return max(1, math.ceil(Fraction(amount_kop) / _rate_kop(stars_rate)))
