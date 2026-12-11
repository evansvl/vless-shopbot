"""Money rules of the referral program and withdrawal (spec 4.14, 4.5, 3.3).

Pure functions over integer kopecks: no I/O, no clock, no storage. A port implementation calls
them inside the transaction of one operation and writes the returned journal entries with
`ON CONFLICT DO NOTHING` (spec 3.3 `bonus_ledger`, `referral_ledger`); `fresh` is that rule in
memory.

Rounding: spec 4.14 gives no rounding rule for a level reward. A reward is the floor of
`amount_kop × percent / 100` in exact integer arithmetic, so a level never gets more than its
percent of the payment and a zero reward writes no entry (spec 3.3: «Нулевые записи не пишутся»).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Literal

from ..errors import Conflict, InsufficientFunds, InvalidInput, Stale
from ..models import PaymentKind, PayMethod, PayoutMethod, WithdrawalFlag, WithdrawalStatus
from .review import ManualReview

if TYPE_CHECKING:
    from ..settings import ReferralSettings, WithdrawalSettings

MAX_LEVELS = 3  # spec 4.14: «от 1 до 3 процентов, по одному на уровень»
YOUNG_WINDOW = timedelta(days=7)  # spec 4.14 `young_referrals`
ANNULMENT_REF = "annulment"  # `ref` of the owner's annulment: one per accrual and restore
WON_SUFFIX = ":won"  # `ref` of a restore is the dispute's ref with this suffix

# Which journal an entry goes to: `bonus_ledger` (withdrawal off) or `referral_ledger` (on).
Journal = Literal["bonus", "referral"]
WithdrawalAction = Literal["paid", "reject", "cancel"]

# An accrual kind and its reversal kind per journal (spec 3.3, 4.5, 4.14).
ACCRUAL_KIND: dict[Journal, str] = {"bonus": "referral", "referral": "reward"}
REVERSAL_KIND: dict[Journal, str] = {"bonus": "referral_reversal", "referral": "reversal"}
# What a won dispute gives back (owner's decision of 01.12.2026).
RESTORE_KIND: dict[Journal, str] = {"bonus": "referral_restore", "referral": "restore"}
_PAYMENT_KINDS = frozenset(
    {"referral", "referral_reversal", "referral_restore", "reward", "reversal", "restore"}
)
_WITHDRAWAL_KINDS = frozenset({"hold", "release"})
_KINDS: dict[Journal, frozenset[str]] = {
    "bonus": frozenset({"referral", "referral_reversal", "referral_restore"}),
    "referral": frozenset({"reward", "reversal", "restore", "hold", "release"}),
}
_POSITIVE = frozenset({"referral", "reward", "release", "referral_restore", "restore"})


def _is_annulment(ref: str | None) -> bool:
    return ref is not None and (ref == ANNULMENT_REF or ref.startswith(ANNULMENT_REF + ":"))


_EXTERNAL: frozenset[str] = frozenset({"merchant", "stars"})
_FLAGS: tuple[WithdrawalFlag, ...] = (
    "self_invite",
    "shared_payer",
    "refunded_referrals",
    "young_referrals",
)


def _kop(value: object, name: str) -> int:
    if type(value) is not int:
        raise TypeError(f"{name}: an int of kopecks is required, got {value!r}")
    return value


def _percent(value: object) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or not 0 <= value <= 100:
        raise ValueError(f"a level percent is a finite Decimal from 0 to 100, got {value!r}")
    return value


@dataclass(frozen=True)
class JournalEntry:
    """One row of `bonus_ledger` or `referral_ledger` written by the referral rules (spec 3.3).

    Signs follow the tables: an accrual and a release are plus, a reversal and a hold are minus.
    `level` and `payment_id` belong to accruals and reversals, `withdrawal_id` to hold and release.
    `ref` names the event of a reversal: the provider's refund or dispute id, or `ANNULMENT_REF`
    for the owner's annulment, which also carries `comment` and `created_by` (spec 4.14).
    """

    journal: Journal
    kind: str
    customer_id: str  # bot_user_id: whose balance the entry moves
    amount_kop: int
    level: int | None = None
    payment_id: str | None = None
    withdrawal_id: str | None = None
    ref: str | None = None
    comment: str | None = None
    created_by: str | None = None

    def __post_init__(self) -> None:
        _kop(self.amount_kop, "amount_kop")
        if self.amount_kop == 0:
            raise ValueError("a journal entry is never zero (spec 3.3 CHECK amount_kop <> 0)")
        if self.kind not in _KINDS.get(self.journal, ()):
            raise ValueError(f"kind {self.kind!r} does not belong to the {self.journal!r} journal")
        if (self.amount_kop > 0) != (self.kind in _POSITIVE):
            raise ValueError(f"wrong sign for {self.kind}: {self.amount_kop}")
        if not self.customer_id:
            raise ValueError("customer_id is required")
        if self.kind in _PAYMENT_KINDS:
            if self.level not in range(1, MAX_LEVELS + 1) or not self.payment_id:
                raise ValueError(f"{self.kind} needs a level 1-3 and a payment_id")
            if self.withdrawal_id is not None:
                raise ValueError(f"{self.kind} has no withdrawal_id")
        else:
            if not self.withdrawal_id:
                raise ValueError(f"{self.kind} needs a withdrawal_id")
            if self.level is not None or self.payment_id is not None:
                raise ValueError(f"{self.kind} has no level and no payment_id")
        is_reversal = self.kind == REVERSAL_KIND[self.journal]
        is_restore = self.kind == RESTORE_KIND[self.journal]
        if (is_reversal or is_restore) != bool(self.ref):
            raise ValueError("a reversal or a restore, and only they, name their event in ref")
        if is_restore and not (self.ref or "").endswith(WON_SUFFIX):
            raise ValueError(f"a restore's ref ends with {WON_SUFFIX}")
        if is_reversal and (self.ref or "").endswith(WON_SUFFIX):
            raise ValueError(f"a reversal's ref never ends with {WON_SUFFIX}")
        if (self.comment is None) != (self.created_by is None):
            raise ValueError("an annulment carries both a comment and its author")
        if (self.comment is not None) != (is_reversal and _is_annulment(self.ref)):
            raise ValueError("only the owner's annulment carries a comment and an author")

    @property
    def key(self) -> tuple[object, ...]:
        """The uniqueness key of the table (spec 3.3, owner's decision of 01.12.2026).

        `UNIQUE (payment_id, kind, bot_user_id, level, ref)` with NULLS NOT DISTINCT for accruals
        and reversals: one accrual per payment and level, one reversal per event, one annulment
        per accrual. `UNIQUE (withdrawal_id, kind)` for hold and release.
        """
        if self.kind in _WITHDRAWAL_KINDS:
            return (self.journal, "withdrawal", self.withdrawal_id, self.kind)
        return (
            self.journal,
            "payment",
            self.payment_id,
            self.kind,
            self.customer_id,
            self.level,
            self.ref,
        )

    @property
    def slot(self) -> tuple[object, ...]:
        """The accrual a reversal belongs to: journal, payment, customer and level."""
        return (self.journal, self.payment_id, self.customer_id, self.level)


def fresh(
    existing: Iterable[JournalEntry], candidates: Iterable[JournalEntry]
) -> tuple[JournalEntry, ...]:
    """The candidates an `INSERT … ON CONFLICT DO NOTHING` would write (spec 3.3).

    A candidate whose key is already taken, by a stored entry or an earlier candidate, is dropped.
    """
    taken = {entry.key for entry in existing}
    out: list[JournalEntry] = []
    for entry in candidates:
        if entry.key not in taken:
            taken.add(entry.key)
            out.append(entry)
    return tuple(out)


# Accrual


def is_external(method: PayMethod) -> bool:
    """A payment that accrues referral rewards: merchant link or stars (spec 4.5, 4.14).

    A balance payment does not accrue a second time: the topup already did. A bonus payment
    is not an external payment either.
    """
    return method in _EXTERNAL


def active_levels(settings: ReferralSettings) -> tuple[Decimal, ...]:
    """Level percents that accrue now; none while the referral program is off (spec 8.4)."""
    return tuple(settings.levels) if settings.enabled else ()


def referral_chain(
    payer_id: str, referred_by: Mapping[str, str | None], depth: int = MAX_LEVELS
) -> tuple[str, ...]:
    """Inviters up the `referred_by_bot_user_id` chain: level 1 first (spec 4.14).

    The spec rules out cycles; should one appear anyway, the chain stops before any customer
    seen already, the payer included, so nobody gets paid twice for one payment.
    """
    chain: list[str] = []
    seen = {payer_id}
    current = referred_by.get(payer_id)
    while current is not None and current not in seen and len(chain) < depth:
        chain.append(current)
        seen.add(current)
        current = referred_by.get(current)
    return tuple(chain)


def level_reward_kop(amount_kop: int, percent: Decimal) -> int:
    """`floor(amount_kop × percent / 100)` in exact integer arithmetic (module docstring)."""
    amount = _kop(amount_kop, "amount_kop")
    if amount < 0:
        raise ValueError("a payment amount is never negative")
    numerator, denominator = _percent(percent).as_integer_ratio()
    return (amount * numerator) // (denominator * 100)


def accrue(
    *,
    payment_id: str,
    amount_kop: int,
    chain: Sequence[str],
    levels: Sequence[Decimal],
    withdrawal_enabled: bool,
) -> tuple[JournalEntry, ...]:
    """Rewards of one successful external payment or topup (spec 4.5, 4.14).

    `amount_kop` is what the invited customer paid outside the bot, in rubles (a stars payment
    is counted in rubles, spec 4.5). `chain[i]` gets `levels[i]`; levels past the chain accrue
    nothing. Withdrawal off writes `referral` to bonuses, on writes `reward` to the referral
    balance. The caller runs this once, in the transaction of the payment's transition to
    succeeded: the table key cannot stop a second accrual into the other journal (a re-run after
    the withdrawal setting changed would write to the other table). Pass `active_levels(...)`:
    with the referral program off nothing accrues.
    """
    if not payment_id:
        raise ValueError("payment_id is required")
    if _kop(amount_kop, "amount_kop") < 0:
        raise ValueError("a payment amount is never negative")
    if len(levels) > MAX_LEVELS:
        raise ValueError("at most three referral levels")
    if len(set(chain)) != len(chain):
        raise ValueError("a referral chain never repeats a customer")
    journal: Journal = "referral" if withdrawal_enabled else "bonus"
    entries = []
    for level, (customer_id, percent) in enumerate(zip(chain, levels, strict=False), start=1):
        reward = level_reward_kop(amount_kop, percent)
        if reward:
            entries.append(
                JournalEntry(
                    journal=journal,
                    kind=ACCRUAL_KIND[journal],
                    customer_id=customer_id,
                    amount_kop=reward,
                    level=level,
                    payment_id=payment_id,
                )
            )
    return tuple(entries)


# Reversal and annulment


def _remaining(entry: JournalEntry, entries: Iterable[JournalEntry]) -> int:
    """What is left of an accrual after the reversals and restores already in the journal."""
    if entry.kind != ACCRUAL_KIND[entry.journal]:
        raise ValueError(f"only an accrual is reversed, not {entry.kind}")
    moved = sum(
        e.amount_kop
        for e in entries
        if e.kind in (REVERSAL_KIND[e.journal], RESTORE_KIND[e.journal]) and e.slot == entry.slot
    )
    return entry.amount_kop + moved


def _reversal(
    entry: JournalEntry, amount_kop: int, ref: str, comment: str | None, actor: str | None
) -> JournalEntry:
    return JournalEntry(
        journal=entry.journal,
        kind=REVERSAL_KIND[entry.journal],
        customer_id=entry.customer_id,
        amount_kop=-amount_kop,
        level=entry.level,
        payment_id=entry.payment_id,
        ref=ref,
        comment=comment,
        created_by=actor,
    )


def reverse(
    entries: Sequence[JournalEntry],
    payment_id: str,
    *,
    ref: str,
    refund_amount: int,
    refunded_total: int,
    payment_amount: int,
    event_is_new: bool,
) -> tuple[JournalEntry, ...]:
    """Reversals for one refund or dispute event `ref` of `payment_id` (spec 4.14).

    Owner's decision of 01.12.2026: a refund reverses in proportion. Each `reward` or `referral`
    of the payment gets, in the same journal and for the same customer and level,
    `floor(accrual × refund_amount / payment_amount)`. The event whose `refunded_total` (all
    refunds and disputes of the payment so far, this one included) reaches `payment_amount`
    reverses exactly what is left, so a fully refunded payment is reversed to the kopeck.
    Nothing is ever reversed beyond the accrual, an annulment included. The three amounts are
    in one unit, the payment's own (kopecks, or stars for a stars payment).

    `entries` holds every journal entry of the payment, reversals included, read under the lock
    of the payment row; current settings and the current chain are not read. Write through
    `fresh`: a repeated event with the same `ref` writes nothing. A dispute won earlier
    (`restore_after_dispute`) no longer counts in `refunded_total`.

    Caller contract (spec 4.14): every refund or dispute event of the payment is first inserted
    into `payment_refund_events` with `ON CONFLICT DO NOTHING`, and `event_is_new` says whether
    that row was inserted; a repeat gets `()`. The journal alone cannot tell: an event that found
    nothing left writes no entry, and its replay after a won dispute would reverse the restored
    money. An event that did write an entry is also refused by its `ref`, as a second line.
    A dispute event goes through `dispute_ref` first.
    """
    if not ref or _is_annulment(ref) or ref.endswith(WON_SUFFIX):
        raise ValueError("a refund or dispute names its own ref")
    for value, name in (
        (refund_amount, "refund_amount"),
        (refunded_total, "refunded_total"),
        (payment_amount, "payment_amount"),
    ):
        _kop(value, name)
    if not 0 < refund_amount <= refunded_total or payment_amount <= 0:
        raise ValueError("amounts: 0 < refund_amount <= refunded_total, payment_amount > 0")
    if not event_is_new:
        return ()
    if any(e.payment_id == payment_id and e.ref == ref for e in entries):
        return ()  # this event was processed: a replay never reverses money restored since
    full = refunded_total >= payment_amount
    out: list[JournalEntry] = []
    for entry in entries:
        if entry.payment_id != payment_id or entry.kind != ACCRUAL_KIND[entry.journal]:
            continue
        left = _remaining(entry, entries)
        share = entry.amount_kop * refund_amount // payment_amount
        amount = left if full else min(share, left)
        if amount > 0:
            out.append(_reversal(entry, amount, ref, None, None))
    return tuple(out)


def annul(
    entry: JournalEntry, entries: Iterable[JournalEntry], *, comment: str, actor: str
) -> JournalEntry | None:
    """An owner's annulment of one accrual (spec 4.14, 7.2 `referral-reversals`).

    It reverses whatever refunds have not reversed yet: later refunds of the payment find
    nothing left. `None` when nothing is left. The ref is `ANNULMENT_REF`, or
    `annulment:<n>` after n restores of won disputes, so the owner can annul once per state:
    a double click writes once, and money a won dispute brought back can still be annulled.
    `entries` are the journal entries of the payment, read under the lock of the payment row.
    The comment is required.
    """
    text = (comment or "").strip()
    if not text:
        raise InvalidInput("Укажите комментарий.", "comment_required")
    if not actor:
        raise ValueError("an annulment needs its author")
    left = _remaining(entry, entries)
    restores = sum(1 for e in entries if e.kind == RESTORE_KIND[e.journal] and e.slot == entry.slot)
    ref = f"{ANNULMENT_REF}:{restores}" if restores else ANNULMENT_REF
    return _reversal(entry, left, ref, text, actor) if left > 0 else None


def dispute_ref(
    payment_id: str, dispute_id: str, recorded_refs: Collection[str]
) -> str | ManualReview:
    """The ref of a dispute event, or `ManualReview` when this id already has a win (spec 4.14).

    `recorded_refs` are the refs in `payment_refund_events` of the payment; a win is recorded
    there as `<id>:won`. After a win, an event with the same id may be a late replay of the
    original webhook or a genuine reopen, and nothing tells them apart, so it writes nothing and
    goes to manual review. A new dispute id is processed as usual.
    """
    if not dispute_id or _is_annulment(dispute_id) or dispute_id.endswith(WON_SUFFIX):
        raise ValueError("a dispute names its own id")
    if dispute_id + WON_SUFFIX in recorded_refs:
        return ManualReview(payment_id, dispute_id, "dispute_after_win")
    return dispute_id


def restore_after_dispute(
    entries: Iterable[JournalEntry], payment_id: str, dispute_ref: str
) -> tuple[JournalEntry, ...]:
    """A won dispute (charged_back → succeeded) gives back what it reversed (01.12.2026).

    Each reversal of `payment_id` with ref `dispute_ref` gets a restore of the same amount, for
    the same customer, level and journal (`referral_restore` in bonuses, `restore` in the
    referral balance), with ref `<dispute_ref>:won`: a repeat writes nothing, and a restore
    never exceeds what that dispute took. An annulment is never undone: if the owner annulled
    the rest after the dispute, the restore still returns only what the dispute took, and the
    owner may annul that too (`annul`). `entries` are read under the lock of the payment row.
    `dispute_ref` is the payment's latest refund or dispute event: per spec 4.5 only
    charged_back → succeeded wins a dispute, and nothing is refunded while charged_back.
    No `event_is_new` here: the win is the conditional transition charged_back → succeeded, and
    a restore row exists exactly when the dispute wrote a reversal, so its key stops a repeat.
    """
    if not dispute_ref or _is_annulment(dispute_ref) or dispute_ref.endswith(WON_SUFFIX):
        raise ValueError("a dispute names its own ref")
    out = []
    for e in entries:
        if e.payment_id == payment_id and e.kind == REVERSAL_KIND[e.journal]:
            if e.ref == dispute_ref:
                out.append(
                    JournalEntry(
                        journal=e.journal,
                        kind=RESTORE_KIND[e.journal],
                        customer_id=e.customer_id,
                        amount_kop=-e.amount_kop,
                        level=e.level,
                        payment_id=e.payment_id,
                        ref=dispute_ref + WON_SUFFIX,
                    )
                )
    return tuple(out)


# Balances


def referral_balance(entries: Iterable[JournalEntry], customer_id: str) -> int:
    """`referral_balance_kop`: the sum of the customer's `referral_ledger` entries (spec 3.3).

    It may be negative after a reversal; withdrawal is then unavailable.
    """
    return sum(
        e.amount_kop for e in entries if e.journal == "referral" and e.customer_id == customer_id
    )


def earned_by_level(entries: Iterable[JournalEntry], customer_id: str) -> dict[int, int]:
    """`ReferralLevel.earned_kop`: accruals minus reversals per level, both journals (spec 4.14)."""
    earned = {level: 0 for level in range(1, MAX_LEVELS + 1)}
    for e in entries:
        if e.customer_id == customer_id and e.kind in _PAYMENT_KINDS:
            assert e.level is not None
            earned[e.level] += e.amount_kop
    return earned


# Withdrawal


def withdrawal_hold(
    *,
    customer_id: str,
    withdrawal_id: str,
    method: PayoutMethod,
    amount_kop: int,
    balance_kop: int,
    settings: WithdrawalSettings,
    has_details: bool,
    has_pending: bool,
    details_updated_at: datetime | None,
    details_seen: datetime,
) -> JournalEntry:
    """The `hold` of a new request → pending, or the refusal the user sees (spec 4.14).

    `balance_kop` is read under the customer's row lock. `withdrawal.enabled` is not checked:
    with withdrawal off the referral balance left stays withdrawable. The method must still be
    in `withdrawal.methods` (owner's decision of 30.11.2026). `details_updated_at` is the time
    the saved details were written (None without them), `details_seen` the `updated_at` of the
    details the customer confirmed; details saved since then refuse the request with
    `payout_details_changed`: money goes only to the account shown (row 3.11).
    """
    amount = _kop(amount_kop, "amount_kop")
    balance = _kop(balance_kop, "balance_kop")
    if has_pending:
        raise Conflict("Заявка на вывод уже в работе.", "withdrawal_pending")
    if method not in settings.methods:
        raise InvalidInput("Этот способ вывода сейчас недоступен.", "withdrawal_method_disabled")
    if not has_details:
        raise InvalidInput("Сначала привяжите реквизиты.", "payout_details_missing")
    if details_updated_at != details_seen:
        raise Conflict("Счёт для вывода изменился.", "payout_details_changed")
    if amount < settings.min_kop.for_method(method):
        raise InvalidInput("Сумма меньше минимальной для этого способа.", "withdrawal_below_min")
    if balance < amount:
        raise InsufficientFunds(amount - balance, "Недостаточно средств на реферальном балансе.")
    return JournalEntry(
        journal="referral",
        kind="hold",
        customer_id=customer_id,
        amount_kop=-amount,
        withdrawal_id=withdrawal_id,
    )


@dataclass(frozen=True)
class WithdrawalDecision:
    """Result of a transition out of pending: the new status and the journal entry, if any."""

    status: WithdrawalStatus
    entry: JournalEntry | None = None
    # The owner repeated the decision already made: nothing changes, the notice may go again.
    repeat: bool = False


_DECIDED: dict[WithdrawalAction, WithdrawalStatus] = {
    "paid": "paid",
    "reject": "rejected",
    "cancel": "cancelled",
}


def decide_withdrawal(
    status: WithdrawalStatus,
    action: WithdrawalAction,
    *,
    customer_id: str,
    withdrawal_id: str,
    amount_kop: int,
    reason: str | None = None,
    decided_reason: str | None = None,
) -> WithdrawalDecision:
    """pending → paid, rejected or cancelled (spec 4.14).

    Only pending moves, as `UPDATE … WHERE status = 'pending'` does: a race of «Выплачено» with
    cancel gets `Stale`. paid is a status only, the hold already took the money; rejected and
    cancelled write a `release` of the held amount. A rejection needs a reason.

    The owner repeating the decision already made (paid again, or reject again with the same
    reason, `decided_reason` being the stored one) gets it back with `repeat` and no entry, so a
    retry after a lost notice can send it (row 3.11). Any other action on a closed request, a
    rejection with another reason and the customer's cancel among them, is `Stale`.
    """
    amount = _kop(amount_kop, "amount_kop")
    if amount <= 0:
        raise ValueError("a withdrawal amount is positive")
    if action not in _DECIDED:
        raise ValueError(f"unknown withdrawal action {action!r}")
    if status != "pending":
        same_reason = (reason or "").strip() == (decided_reason or "").strip()
        if action != "cancel" and status == _DECIDED[action]:
            if action == "paid" or same_reason:
                return WithdrawalDecision(status, repeat=True)
        if status == "cancelled":
            # The customer's cancel has no notice of its own: the bot says it in place.
            raise Stale("Заявка уже отменена.", "withdrawal_cancelled")
        raise Stale("Заявка уже рассмотрена.", "withdrawal_decided")
    if action == "reject" and not (reason or "").strip():
        raise InvalidInput("Укажите причину отказа.", "reason_required")
    if action == "paid":
        return WithdrawalDecision("paid")
    release = JournalEntry(
        journal="referral",
        kind="release",
        customer_id=customer_id,
        amount_kop=amount,
        withdrawal_id=withdrawal_id,
    )
    return WithdrawalDecision(_DECIDED[action], release)


# Flags for the owner


@dataclass(frozen=True)
class RewardSource:
    """A payment of an invited customer that accrued to the requester, at any level (spec 4.14)."""

    invitee_id: str
    payer_tg_user_id: int | None
    paid_at: datetime
    reward_kop: int  # what this payment accrued to the requester
    refunded: bool = False  # the payment was refunded or disputed

    def __post_init__(self) -> None:
        _kop(self.reward_kop, "reward_kop")
        if self.paid_at.tzinfo is None:
            raise ValueError("paid_at needs a time zone")


def withdrawal_flags(
    *,
    requester_tg_user_id: int | None,
    sources: Collection[RewardSource],
    now: datetime,
) -> tuple[WithdrawalFlag, ...]:
    """Hints for the owner, counted on a request and on each opening (spec 4.14).

    They only inform: the decision is the owner's. Order follows `WithdrawalFlag`.
    """
    flags: set[WithdrawalFlag] = set()
    if requester_tg_user_id is not None and any(
        s.payer_tg_user_id == requester_tg_user_id for s in sources
    ):
        flags.add("self_invite")
    invitees_by_payer: dict[int, set[str]] = {}
    for s in sources:
        if s.payer_tg_user_id is not None:
            invitees_by_payer.setdefault(s.payer_tg_user_id, set()).add(s.invitee_id)
    if any(len(invitees) > 1 for invitees in invitees_by_payer.values()):
        flags.add("shared_payer")
    if any(s.refunded for s in sources):
        flags.add("refunded_referrals")
    total = sum(s.reward_kop for s in sources)
    young = sum(s.reward_kop for s in sources if s.paid_at >= now - YOUNG_WINDOW)
    if total > 0 and 2 * young > total:
        flags.add("young_referrals")
    return tuple(flag for flag in _FLAGS if flag in flags)


# Welcome discount


def is_first_purchase(paid_kinds: Iterable[PaymentKind]) -> bool:
    """No paid payment in this bot except topups; balance payments count (spec 4.5, 4.13).

    `paid_kinds` are the kinds of the customer's payments that succeeded at some point.
    """
    return all(kind == "topup" for kind in paid_kinds)


def welcome_percent(settings: ReferralSettings, *, referred: bool, first_purchase: bool) -> Decimal:
    """The invited customer's discount on the first purchase, else 0 (spec 4.5, 4.14)."""
    if settings.enabled and referred and first_purchase:
        return settings.welcome_percent
    return Decimal(0)


def discounted_kop(amount: int | Decimal, percent: Decimal) -> int:
    """`amount × (1 − percent / 100)` rounded to the kopeck half up (spec 3.3, 4.5).

    Spec 3.3: only the total is rounded, `ROUND_HALF_UP` as in standalone; the discount line is
    the difference between the amounts before and after it, never a separately rounded share.
    `amount` may be an unrounded Decimal of kopecks, such as a stars price at the team's rate.
    """
    value = Decimal(amount)
    if not value.is_finite() or value < 0:
        raise ValueError(f"an amount is a finite non-negative number of kopecks, got {amount!r}")
    exact = value * (100 - _percent(percent)) / 100
    return int(exact.quantize(Decimal(1), rounding=ROUND_HALF_UP))
