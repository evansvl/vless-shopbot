"""Bonus spending on orders and the payment lifecycle it follows (spec 4.5, 3.3 bonus_ledger).

Pure functions over integer kopecks. They return the journal rows to write; the port
implementation writes them with `ON CONFLICT DO NOTHING` on `BonusEntry.key`, in the same
transaction as the payment change (spec 3.3 bonus_ledger, 4.5).

Referral accruals (`referral`, `referral_reversal`) are written by `money.referrals`; this module
only checks their sign and level so that one row type serves the whole journal.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from ..errors import Stale
from ..models import BonusEntryKind, PaymentKind, PaymentStatus, PayMethod

# Payment lifecycle (spec 4.5): every allowed (from, to) pair.
PAYMENT_TRANSITIONS: frozenset[tuple[PaymentStatus, PaymentStatus]] = frozenset(
    {
        ("pending", "succeeded"),
        ("pending", "cancelled"),
        ("pending", "failed"),
        ("cancelled", "succeeded"),
        ("failed", "succeeded"),
        ("succeeded", "refunded"),
        ("succeeded", "charged_back"),
        ("refunded", "charged_back"),
        ("charged_back", "succeeded"),
    }
)

_SIGN: dict[str, int] = {
    "referral": 1,
    "referral_reversal": -1,
    "referral_restore": 1,  # gives back referral bonuses reversed by a dispute that was won
    "spend": -1,
    "spend_release": 1,
    "spend_late": -1,
}
_LEVELLED = ("referral", "referral_reversal", "referral_restore")

# UNIQUE (payment_id, kind, bot_user_id, level, ref) NULLS NOT DISTINCT of spec 3.3 bonus_ledger.
BonusKey = tuple[str, str, str, int | None, str | None]


def check_transition(prev: PaymentStatus, new: PaymentStatus) -> None:
    """Raises ValueError for a status change the lifecycle of spec 4.5 does not have."""
    if (prev, new) not in PAYMENT_TRANSITIONS:
        raise ValueError(f"payment cannot go {prev} -> {new} (spec 4.5)")


@dataclass(frozen=True)
class BonusEntry:
    """One row of `bonus_ledger` (spec 3.3): plus accrues, minus spends."""

    customer_id: str  # bot_user_id: whose bonus balance
    kind: BonusEntryKind
    amount_kop: int
    payment_id: str
    level: int | None = None  # only referral, referral_reversal and referral_restore, 1-3 (4.14)
    ref: str | None = None  # refund or dispute id: partial reversals of one slot differ by it

    def __post_init__(self) -> None:
        if type(self.amount_kop) is not int or self.amount_kop == 0:
            raise ValueError("bonus entry amount must be a non-zero int (CHECK amount_kop <> 0)")
        sign = _SIGN.get(self.kind)
        if sign is None:
            raise ValueError(f"unknown bonus entry kind {self.kind!r}")
        if (self.amount_kop > 0) != (sign > 0):
            raise ValueError(f"{self.kind} entry has the wrong sign: {self.amount_kop}")
        levelled = self.kind in _LEVELLED
        if levelled != (self.level is not None) or (levelled and not 1 <= self.level <= 3):
            raise ValueError("level is set only on referral entries and lies in 1..3")
        if not self.payment_id or not self.customer_id:
            raise ValueError("bonus entry needs payment_id and customer_id")

    @property
    def key(self) -> BonusKey:
        """Idempotency key: a repeated event yields the same key and writes nothing (spec 3.3)."""
        return (self.payment_id, self.kind, self.customer_id, self.level, self.ref)


def bonus_balance(entries: Iterable[BonusEntry]) -> int:
    """`bonus_balance_kop` equals the sum of its journal (spec 3.3 bonus_ledger)."""
    return sum(e.amount_kop for e in entries)


def _percent(value: Decimal | int) -> Fraction:
    share = Fraction(value)
    if not 0 <= share <= 100:
        raise ValueError(f"percent out of 0..100: {value}")
    return share


def bonus_cap_kop(amount_kop: int, bonus_cap: Decimal | int) -> int:
    """Most bonuses an order may use: `bonus_cap` % of the sum after discounts, rounded down.

    Spec 4.5: «Бонусами можно оплатить не больше `referrals.bonus_cap` % суммы после скидок».
    Rounding down keeps the cap a true upper bound.
    """
    if amount_kop < 0:
        raise ValueError("amount must not be negative")
    return int(amount_kop * _percent(bonus_cap) / 100)


@dataclass(frozen=True)
class BonusSplit:
    """How an order is paid: bonuses, the rest, and the payment method (spec 4.5)."""

    bonus_kop: int
    payable_kop: int  # what goes to the invoice or is charged from the main balance
    method: PayMethod  # bonus when nothing is left to pay


def split_bonus(
    after_discounts_kop: int,
    bonus_balance_kop: int,
    bonus_cap: Decimal | int,
    *,
    use_bonus: bool,
    method: Literal["merchant", "stars", "balance"],
    kind: PaymentKind,
    min_payment_kop: int,
) -> BonusSplit:
    """Bonuses and the payable rest of an order (spec 4.5 «Скидки, бонусы и рефералка»).

    - Bonuses: at most `bonus_cap` % of the sum after discounts and never from a negative
      bonus balance («Пока он меньше нуля, бонусами не платят»).
    - method balance: «минимума нет и итог не обнуляется: списывается ровно итог расчёта».
    - merchant: the external part is at least `min_payment_kop`, so fewer bonuses are taken;
      a purchase or renewal below the minimum even without bonuses counts as zero.
      Upgrade and devices below the minimum are pricing's job (raised or not offered, spec 3.3),
      so they must not reach this function.
    - stars: no `min_payment_kop`, any positive rest gives at least one star.
    - Nothing left to pay (bonuses covered it or the total is 0): method bonus, no invoice.
    """
    if kind == "topup":
        raise ValueError("no bonuses apply to a topup (spec 4.13)")
    if after_discounts_kop < 0:
        raise ValueError("order sum must not be negative")
    total = after_discounts_kop
    if total == 0:
        return BonusSplit(0, 0, "bonus")
    if method == "merchant" and total < min_payment_kop:
        if kind in ("purchase", "renewal"):
            return BonusSplit(0, 0, "bonus")
        raise ValueError(f"{kind} below the minimum is settled by pricing (spec 3.3)")
    want = 0
    if use_bonus and bonus_balance_kop > 0:
        want = min(bonus_balance_kop, bonus_cap_kop(total, bonus_cap))
    if method == "merchant" and want < total and total - want < min_payment_kop:
        want = total - min_payment_kop
    payable = total - want
    return BonusSplit(want, payable, "bonus" if payable == 0 else method)


def reserve(
    customer_id: str, payment_id: str, bonus_balance_kop: int, amount_kop: int
) -> BonusEntry | None:
    """`spend` row that reserves bonuses for an order; None when no bonuses are used.

    Spec 4.5: «условное обновление `bonus_balance_kop` и запись `spend` в одной транзакции»,
    i.e. `UPDATE … WHERE bonus_balance_kop >= x`. A balance that no longer covers the amount
    means the quote is stale.
    """
    if amount_kop < 0:
        raise ValueError("bonus amount must not be negative")
    if amount_kop == 0:
        return None
    if bonus_balance_kop < amount_kop:
        raise Stale("Бонусов стало меньше. Обновите экран и попробуйте снова.", "bonus_changed")
    return BonusEntry(customer_id, "spend", -amount_kop, payment_id)


def release(spend: BonusEntry) -> BonusEntry:
    """`spend_release` for a cancelled or failed invoice, to whoever spent (spec 3.3, 4.5)."""
    if spend.kind != "spend":
        raise ValueError("only a spend entry is released")
    return BonusEntry(spend.customer_id, "spend_release", -spend.amount_kop, spend.payment_id)


def spend_late(spend: BonusEntry) -> BonusEntry:
    """`spend_late` when a cancelled or failed invoice succeeds after all (spec 4.5).

    The balance may go negative: «баланс может уйти в минус».
    """
    if spend.kind != "spend":
        raise ValueError("only a spend entry is spent again")
    return BonusEntry(spend.customer_id, "spend_late", spend.amount_kop, spend.payment_id)


def on_transition(
    prev: PaymentStatus, new: PaymentStatus, spend: BonusEntry | None
) -> tuple[BonusEntry, ...]:
    """Bonus rows a payment status change writes (spec 4.5 tables of merchant and stars).

    pending -> cancelled or failed releases the reserve; cancelled or failed -> succeeded spends
    it again. A success never rolls bonuses back («Успешную оплату бонусы и промокод никогда
    не откатывают»), so refunds and disputes write nothing here.
    """
    check_transition(prev, new)
    if spend is None:
        return ()
    if prev == "pending" and new in ("cancelled", "failed"):
        return (release(spend),)
    if prev in ("cancelled", "failed") and new == "succeeded":
        return (spend_late(spend),)
    return ()
