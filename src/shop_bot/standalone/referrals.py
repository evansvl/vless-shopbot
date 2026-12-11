"""Standalone `Referrals`: levels, the referral balance and withdrawal (spec 4.14, row 2.6).

Storage (migration `shop_0025`): accruals go to the bonus journal (`v5_bonus_ledger`,
`bonus_balance`) while withdrawal is off and to `v5_referral_ledger` (`referral_balance_kop`)
while it is on; payout details are `v5_payout_details`, requests `v5_withdrawal_requests`.
Every money decision comes from `vless_shopbot_core.money.referrals`; the journal writers are
those of `balance` (`ON CONFLICT DO NOTHING`, balances moved only by inserted rows).

Where the money moves:

- accrual: once per payment, in the transaction that makes it succeed. An order paid outside
  the bot accrues in the engine's `_fulfill` (`Commerce._referral_rewards_in` of the
  application's `Commerce`, every path: the ports, the old webhook routes, recovery), which runs
  once per order; a topup in `balance.credit_topup_in`. A payment from the balance or by
  bonuses never accrues. The one-level reward of older versions (`referral_payment:*`) is no
  longer written, so nothing accrues twice; its old rows are reversed by `Billing.refund` as
  before and are invisible to the rules here;
- refund and dispute of an order: `order_event_in`, from the provider event of the ports and
  from `Billing.refund` (`Commerce._refund_referrals_in`): the `v5_payment_refund_events` row
  first, the proportional reversals only when it is new; a dispute after a won one goes to the
  operations queue. A won dispute restores what it reversed (`order_won_in`);
- the owner: `StandaloneReferrals.decide` («Выплачено», «Отказ»), `annul`, `reveal` (the web
  panel of row 4.5 calls them; each writes `v5_audit`).

Payout details are sealed with AES-256-GCM under the installation key `SHOPBOT_SECRETS_KEY`
(`ctx.secrets_key`, else the environment; plan row 6.2 makes the installer create it), bound to
the customer and the method, with a key id for rotation (`payout_crypto`). Only the hint is
stored in clear; details are never logged.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy import exists, func, select
from sqlalchemy.dialects.postgresql import insert

from vless_shopbot_core.errors import Conflict, InvalidInput, NotFound
from vless_shopbot_core.models import (
    OwnerEvent,
    PaymentStatus,
    PayoutDetailsHint,
    PayoutMethod,
    ReferralInfo,
    ReferralLevel,
    ShopScope,
    WithdrawalFlag,
)
from vless_shopbot_core.models import WithdrawalRequest as WithdrawalView
from vless_shopbot_core.money.balance import (
    RefundEvent,
    refund_status,
    refund_totals,
    won_ref,
)
from vless_shopbot_core.money.referrals import (
    ACCRUAL_KIND,
    JournalEntry,
    RewardSource,
    WithdrawalAction,
    accrue,
    active_levels,
    annul,
    decide_withdrawal,
    dispute_ref,
    earned_by_level,
    restore_after_dispute,
    reverse,
    withdrawal_flags,
    withdrawal_hold,
)
from vless_shopbot_core.money.review import ManualReview
from vless_shopbot_core.payout_details import payout_hint
from vless_shopbot_core.render import withdrawal_notice
from vless_shopbot_core.texts import render
from vless_shopbot_infrastructure.db import (
    Account,
    Alias,
    Audit,
    Ledger,
    Order,
    PaymentRefundEvent,
    PayoutDetail,
    ReferralLedger,
    WithdrawalRequest,
    uid,
)

from .balance import (
    bonus_available,
    insert_event_in,
    journal_entries_in,
    kop_exact,
    referral_chain_in,
    refund_events_in,
    rubles_text,
    write_journal_in,
)
from .context import StandaloneContext
from .payout_crypto import KEY_ENV, OLD_KEYS_ENV, PayoutCipher, payout_cipher

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from vless_shopbot_core.settings import ShopSettings

    from .payments import StandalonePayments

__all__ = [
    "StandaloneReferrals",
    "accrue_order_in",
    "make",
    "order_event_in",
    "order_status_in",
    "order_won_in",
]

PAID_STATUSES = ("succeeded", "refunded", "charged_back")


# --- encryption of payout details -----------------------------------------------------------------


def cipher(ctx: StandaloneContext) -> PayoutCipher:
    """The installation's cipher of payout details; a clear error on an invalid key."""
    return payout_cipher(ctx.secrets_key or ctx.env.get(KEY_ENV), ctx.env.get(OLD_KEYS_ENV))


# --- money of payments (inside the engine's or the ports' transaction) --------------------------


def accrue_order_in(
    session: Session, account_id: int, order: Order, settings: ShopSettings, at: datetime
) -> tuple[JournalEntry, ...]:
    """Rewards of an order paid outside the bot, by levels up the chain (spec 4.5, 4.14).

    Called once per order, in the transaction of its fulfilment. The amount is the order's in
    rubles, also for stars (spec 4.5). The journal follows the withdrawal setting now.
    """
    referrals = settings.referrals
    entries = accrue(
        payment_id=order.id,
        amount_kop=kop_exact(order.amount),
        chain=referral_chain_in(session, account_id),
        levels=active_levels(referrals),
        withdrawal_enabled=referrals.withdrawal.enabled,
    )
    return write_journal_in(session, entries, at)


def _locked_order(session: Session, order_id: str) -> Order:
    order = session.scalar(
        select(Order)
        .where(Order.id == order_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if order is None:
        raise NotFound("Платёж не найден.")
    return order


def order_event_in(
    session: Session,
    order_id: str,
    kind: str,
    ref: str,
    amount_kop: int,
    at: datetime,
) -> ManualReview | None:
    """A provider refund or dispute of an order: the event row, then its reversals (spec 4.14).

    Under the lock of the order row. A repeat of the event writes nothing, also when the
    first one reversed nothing; a dispute with an id already won goes to the operations queue.
    Amounts are in the order's kopecks.
    """
    from .jobs import record_manual_review

    order = _locked_order(session, order_id)
    events = refund_events_in(session, order.id)
    recorded = {event.ref for event in events}
    if kind == "dispute":
        checked = dispute_ref(order.id, ref, recorded)
        if isinstance(checked, ManualReview):
            record_manual_review(session, checked, at)
            return checked
    event = RefundEvent(order.id, ref, kind, amount_kop, 0, 0)  # type: ignore[arg-type]
    if not insert_event_in(session, event, at):
        return None
    write_journal_in(
        session,
        reverse(
            journal_entries_in(session, order.id),
            order.id,
            ref=ref,
            refund_amount=amount_kop,
            refunded_total=refund_totals([*events, event], order.id).refunded,
            payment_amount=kop_exact(order.amount),
            event_is_new=True,
        ),
        at,
    )
    return None


def order_won_in(session: Session, order_id: str, ref: str, base: PaymentStatus, at: datetime):
    """charged_back -> succeeded of an order: the dispute's reversals come back (01.12.2026).

    `base` is the status the order has without its refund events.
    """
    order = _locked_order(session, order_id)
    events = refund_events_in(session, order.id)
    if won_ref(ref) in {event.ref for event in events}:
        return
    dispute = next((e for e in events if e.ref == ref and e.kind == "dispute"), None)
    if dispute is None or order_status_in(session, order, base) != "charged_back":
        raise Conflict("Спора по этому платежу нет.", "no_dispute")
    won = RefundEvent(order.id, won_ref(ref), "dispute_won", dispute.amount_kop, 0, 0)
    if insert_event_in(session, won, at):
        write_journal_in(
            session, restore_after_dispute(journal_entries_in(session, order.id), order.id, ref), at
        )


def order_status_in(
    session: Session, order: Order, base: PaymentStatus, *, by_provider: bool = False
) -> PaymentStatus:
    """The status of a paid order after its refund and dispute events (spec 4.5).

    The events are replayed in order with `money.balance.refund_status`; a won dispute brings
    charged_back back to succeeded. An order that did not succeed keeps `base`.

    `by_provider`: `base` (refunded or charged_back) comes only from the provider's checkout
    statuses, which carry no amounts (review of 892eb86). Then the ledger decides: a chargeback
    whose last dispute event was won is the replayed status, a lost or unrecorded one stays
    charged_back; refunds that do not cover the order keep it paid.
    """
    if base not in ("succeeded", "refunded", "charged_back"):
        return base
    rows = session.scalars(
        select(PaymentRefundEvent)
        .where(PaymentRefundEvent.payment_id == order.id)
        .order_by(PaymentRefundEvent.id)
    ).all()
    if not rows:
        return base
    amount = kop_exact(order.amount)
    status: PaymentStatus = "succeeded"
    seen: list[RefundEvent] = []
    last_dispute = None
    for row in rows:
        event = RefundEvent(
            row.payment_id,
            row.ref,
            row.kind,  # type: ignore[arg-type]
            row.amount_kop,
            row.reversed_kop,
            row.shortfall_kop,
        )
        seen.append(event)
        if event.kind in ("dispute", "dispute_won"):
            last_dispute = event.kind
        if event.kind == "dispute_won":
            # The won dispute no longer counts (`refund_totals`), the refunds before it still do:
            # a full refund stays refunded, a partial one leaves the payment succeeded.
            refunded = refund_totals(seen, order.id).refunded
            status = refund_status("succeeded", "refund", refunded=refunded, payment_amount=amount)
            continue
        refunded = refund_totals(seen, order.id).refunded
        status = refund_status(status, event.kind, refunded=refunded, payment_amount=amount)
    if base == "charged_back":
        return status if last_dispute == "dispute_won" else "charged_back"
    if base == "refunded" and by_provider:
        # The provider said refund; the recorded amounts say whether all of it came back.
        if any(event.kind == "refund" for event in seen):
            return status
        return "refunded" if status == "succeeded" else status
    return "refunded" if base == "refunded" and status == "succeeded" else status


# --- reading ---------------------------------------------------------------------------------------


def customer_journal_in(session: Session, account_id: int) -> list[JournalEntry]:
    """The customer's referral rows of both journals (spec 4.14 `earned_by_level`)."""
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
                Ledger.account_id == account_id,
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
            select(ReferralLedger).where(ReferralLedger.account_id == account_id)
        )
    ]
    return entries


def flags_in(session: Session, account: Account, at: datetime) -> tuple[WithdrawalFlag, ...]:
    """Hints for the owner from the payments that accrued to the requester (spec 4.14)."""
    accrued: dict[str, int] = {}
    for entry in customer_journal_in(session, account.id):
        if entry.kind == ACCRUAL_KIND[entry.journal] and entry.payment_id is not None:
            accrued[entry.payment_id] = accrued.get(entry.payment_id, 0) + entry.amount_kop
    sources = []
    for payment_id, reward in accrued.items():
        order = session.get(Order, payment_id)
        if order is None:
            continue
        payer = session.get(Account, order.account_id)
        refunded = session.scalar(
            select(exists().where(PaymentRefundEvent.payment_id == payment_id))
        )
        sources.append(
            RewardSource(
                invitee_id=str(order.account_id),
                payer_tg_user_id=payer.telegram_id if payer else None,
                paid_at=order.fulfilled_at or order.created_at,
                reward_kop=reward,
                refunded=bool(refunded),
            )
        )
    return withdrawal_flags(requester_tg_user_id=account.telegram_id, sources=sources, now=at)


def _view(row: WithdrawalRequest) -> WithdrawalView:
    return WithdrawalView(
        id=row.id,
        method=row.method,  # type: ignore[arg-type]
        amount_kop=row.amount_kop,
        status=row.status,  # type: ignore[arg-type]
        details_hint=row.details_hint,
        created_at=row.created_at,
        flags=tuple(row.flags or ()),
        reason=row.reason,
        decided_at=row.decided_at,
    )


def _write(session: Session, entries: Iterable[JournalEntry | None], at: datetime) -> None:
    write_journal_in(session, [e for e in entries if e is not None], at)


# --- the port ----------------------------------------------------------------------------------------


class StandaloneReferrals:
    """`Referrals` of one standalone installation, with the owner's operations."""

    def __init__(self, ctx: StandaloneContext):
        self.ctx = ctx

    @property
    def payments(self) -> StandalonePayments:
        return self.ctx.port("payments")

    # --- Referrals ---------------------------------------------------------------------------

    async def info(self, s: ShopScope, customer_id: str) -> ReferralInfo:
        """Own code, levels with invited and earned per level, balances (spec 4.14)."""
        self._own(s)
        settings = (await self.ctx.settings()).settings.referrals

        def work() -> ReferralInfo:
            with self.ctx.transaction() as session:
                account = self.payments._account(session, customer_id)
                customer = self.ctx.port("customers").customer_in(session, account)
                earned = earned_by_level(customer_journal_in(session, account.id), str(account.id))
                levels, invited = [], {account.id}
                for number, percent in enumerate(settings.levels, start=1):
                    invited = set(
                        session.scalars(select(Account.id).where(Account.referrer_id.in_(invited)))
                    )
                    levels.append(
                        ReferralLevel(
                            level=number,
                            percent=percent,
                            invited=len(invited),
                            earned_kop=earned[number],
                        )
                    )
                return ReferralInfo(
                    ref_code=customer.ref_code,
                    levels=tuple(levels),
                    payout="withdrawal" if settings.withdrawal.enabled else "bonus",
                    bonus_balance_kop=bonus_available(account),
                    referral_balance_kop=account.referral_balance_kop,
                    welcome_percent=settings.welcome_percent,
                )

        return await self.payments._run(work)

    async def payout_details(self, s: ShopScope, customer_id: str) -> list[PayoutDetailsHint]:
        """Hints of saved details, never the details (spec 4.14)."""
        self._own(s)

        def work() -> list[PayoutDetailsHint]:
            with self.ctx.transaction() as session:
                account = self.payments._account(session, customer_id)
                rows = session.scalars(
                    select(PayoutDetail)
                    .where(PayoutDetail.account_id == account.id)
                    .order_by(PayoutDetail.method)
                )
                return [
                    PayoutDetailsHint(
                        method=row.method,  # type: ignore[arg-type]
                        hint=row.details_hint,
                        updated_at=row.updated_at,
                    )
                    for row in rows
                ]

        return await self.payments._run(work)

    async def save_payout_details(
        self, s: ShopScope, customer_id: str, method: PayoutMethod, details: str
    ) -> PayoutDetailsHint:
        """Checks the format, encrypts and keeps the details of an enabled method (spec 4.14)."""
        self._own(s)
        settings = (await self.ctx.settings()).settings.referrals.withdrawal
        if method not in settings.methods:
            raise InvalidInput("Этот способ вывода недоступен.", "withdrawal_method_disabled")
        hint = payout_hint(method, details)
        sealer = cipher(self.ctx)
        now = self.ctx.clock.now()

        def work() -> PayoutDetailsHint:
            with self.ctx.transaction() as session:
                account = self.payments._account(session, customer_id)
                sealed = sealer.seal(details.strip(), account.id, method)
                upsert = insert(PayoutDetail).values(
                    id=uid(),
                    account_id=account.id,
                    method=method,
                    details_enc=sealed,
                    details_hint=hint,
                    updated_at=now,
                )
                # Each save gets its own time even within one clock tick: a withdrawal request
                # compares it with the details the customer confirmed (row 3.11).
                later = PayoutDetail.updated_at + timedelta(microseconds=1)
                updated = session.scalar(
                    upsert.on_conflict_do_update(
                        index_elements=[PayoutDetail.account_id, PayoutDetail.method],
                        set_={
                            "details_enc": sealed,
                            "details_hint": hint,
                            "updated_at": func.greatest(upsert.excluded.updated_at, later),
                        },
                    ).returning(PayoutDetail.updated_at)
                )
            return PayoutDetailsHint(method=method, hint=hint, updated_at=updated)

        return await self.payments._run(work)

    async def withdrawal(self, s: ShopScope, customer_id: str) -> WithdrawalView | None:
        """The request in work, or else the latest one (spec 4.14)."""
        self._own(s)

        def work() -> WithdrawalView | None:
            with self.ctx.transaction() as session:
                account = self.payments._account(session, customer_id)
                rows = session.scalars(
                    select(WithdrawalRequest)
                    .where(WithdrawalRequest.account_id == account.id)
                    .order_by(
                        (WithdrawalRequest.status == "pending").desc(),
                        WithdrawalRequest.created_at.desc(),
                        WithdrawalRequest.id.desc(),
                    )
                    .limit(1)
                ).all()
                return _view(rows[0]) if rows else None

        return await self.payments._run(work)

    async def request_withdrawal(
        self,
        s: ShopScope,
        customer_id: str,
        method: PayoutMethod,
        amount_kop: int,
        details_seen: datetime,
        request_key: str,
    ) -> WithdrawalView:
        """Holds the amount and opens a request; one in work at a time (spec 4.14)."""
        self._own(s)
        settings = (await self.ctx.settings()).settings.referrals.withdrawal
        view, _ = await self.payments._run(
            self._request, customer_id, method, amount_kop, request_key, settings, details_seen
        )
        return view

    async def cancel_withdrawal(
        self, s: ShopScope, customer_id: str, withdrawal_id: str, request_key: str
    ) -> WithdrawalView:
        """pending -> cancelled with a release of the hold; a decided one is `Stale` (4.14)."""
        self._own(s)
        return await self.payments._run(
            self._decide, withdrawal_id, "cancel", None, None, customer_id, request_key
        )

    # --- the owner (web panel, row 4.5) ------------------------------------------------------

    async def decide(
        self,
        s: ShopScope,
        withdrawal_id: str,
        action: WithdrawalAction,
        reason: str | None,
        actor: str,
    ) -> WithdrawalView:
        """«Выплачено» (paid) or «Отказ» (reject) with a reason; the customer is told (4.14)."""
        self._own(s)
        if action not in ("paid", "reject"):
            raise ValueError(f"the owner decides paid or reject, not {action!r}")
        settings = (await self.ctx.settings()).settings
        return await self.payments._run(
            self._decide, withdrawal_id, action, reason, actor, None, None, settings
        )

    async def annul(
        self, s: ShopScope, payment_id: str, customer_id: str, level: int, comment: str, actor: str
    ) -> None:
        """The owner annuls one accrual with a comment (spec 4.14 `referral-reversals`)."""
        self._own(s)
        await self.payments._run(self._annul, payment_id, customer_id, level, comment, actor)

    async def reveal(self, s: ShopScope, withdrawal_id: str, actor: str) -> str:
        """The decrypted details of a request for the owner; each opening is audited."""
        self._own(s)
        opener = cipher(self.ctx)

        def work() -> str:
            with self.ctx.transaction() as session:
                row = session.get(WithdrawalRequest, withdrawal_id)
                if row is None:
                    raise NotFound("Заявка не найдена.")
                # A merged account keeps details sealed for the account it absorbed (`Alias`).
                merged = session.scalars(
                    select(Alias.old_id).where(Alias.canonical_id == row.account_id)
                )
                details = opener.open(row.details_enc, [row.account_id, *merged], row.method)
                session.add(
                    Audit(
                        action="payout_details_opened",
                        target=row.id,
                        reason="Владелец открыл реквизиты заявки.",
                        details={"actor": actor},
                    )
                )
                return details

        return await self.payments._run(work)

    async def flags(self, s: ShopScope, withdrawal_id: str) -> tuple[WithdrawalFlag, ...]:
        """The owner's hints counted again on opening a request (spec 4.14)."""
        self._own(s)

        def work() -> tuple[WithdrawalFlag, ...]:
            with self.ctx.transaction() as session:
                row = session.get(WithdrawalRequest, withdrawal_id)
                if row is None:
                    raise NotFound("Заявка не найдена.")
                account = session.get(Account, row.account_id)
                return flags_in(session, account, self.ctx.clock.now())

        return await self.payments._run(work)

    # --- worker thread -------------------------------------------------------------------------

    def _request(
        self,
        customer_id: str,
        method: PayoutMethod,
        amount_kop: int,
        request_key: str,
        settings: Any,
        details_seen: datetime,
    ) -> tuple[WithdrawalView, int]:
        now = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            account = self.payments._account(session, customer_id, lock=True)
            known = session.scalar(
                select(WithdrawalRequest).where(
                    WithdrawalRequest.account_id == account.id,
                    WithdrawalRequest.request_key == request_key,
                )
            )
            if known is not None:
                return _view(known), account.id
            detail = session.scalar(
                select(PayoutDetail).where(
                    PayoutDetail.account_id == account.id, PayoutDetail.method == method
                )
            )
            pending = session.scalar(
                select(
                    exists().where(
                        WithdrawalRequest.account_id == account.id,
                        WithdrawalRequest.status == "pending",
                    )
                )
            )
            withdrawal_id = uid()
            hold = withdrawal_hold(
                customer_id=str(account.id),
                withdrawal_id=withdrawal_id,
                method=method,
                amount_kop=amount_kop,
                balance_kop=account.referral_balance_kop,
                settings=settings,
                has_details=detail is not None,
                has_pending=bool(pending),
                details_updated_at=detail.updated_at if detail is not None else None,
                details_seen=details_seen,
            )
            assert detail is not None
            row = WithdrawalRequest(
                id=withdrawal_id,
                account_id=account.id,
                request_key=request_key,
                method=method,
                details_enc=detail.details_enc,
                details_hint=detail.details_hint,
                amount_kop=amount_kop,
                status="pending",
                flags=list(flags_in(session, account, now)),
                created_at=now,
            )
            session.add(row)
            session.flush()
            write_journal_in(session, [hold], now)
            self._tell_owner_in("withdrawal_requested", row)
            return _view(row), account.id

    def _decide(
        self,
        withdrawal_id: str,
        action: WithdrawalAction,
        reason: str | None,
        actor: str | None,
        customer_id: str | None = None,
        request_key: str | None = None,
        settings: ShopSettings | None = None,
    ) -> WithdrawalView:
        """One transition out of pending under the customer's and the request's locks.

        The notice goes to the outbox in the same transaction (row 3.11): the owner's decision
        to the customer (`settings` given), the customer's cancel to the owner. The owner
        repeating a decision gets it back and queues the notice again; the key keeps it single.
        """
        now = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            row = session.get(WithdrawalRequest, withdrawal_id)
            if customer_id is not None:
                account = self.payments._account(session, customer_id)
                if row is None or row.account_id != account.id:
                    raise NotFound("Заявка не найдена.")
            elif row is None:
                raise NotFound("Заявка не найдена.")
            if request_key is not None and row.decided_key == request_key:
                return _view(row)  # a repeat of this cancellation
            self.payments.engine()._lock_accounts_in(session, [row.account_id])
            row = session.scalar(
                select(WithdrawalRequest)
                .where(WithdrawalRequest.id == withdrawal_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if request_key is not None and row.decided_key == request_key:
                return _view(row)
            decision = decide_withdrawal(
                row.status,  # type: ignore[arg-type]
                action,
                customer_id=str(row.account_id),
                withdrawal_id=row.id,
                amount_kop=row.amount_kop,
                reason=reason,
                decided_reason=row.reason,
            )
            if decision.repeat:
                self._tell_customer_in(row, settings)
                return _view(row)
            row.status, row.decided_at, row.decided_key = decision.status, now, request_key
            row.decided_by = actor
            if action == "reject":
                row.reason = (reason or "").strip()
            session.flush()
            _write(session, [decision.entry], now)
            if actor is not None:
                session.add(
                    Audit(
                        action="withdrawal_" + decision.status,
                        target=row.id,
                        reason=(row.reason or "Заявка на вывод выплачена.")[:500],
                        details={"actor": actor, "amount_kop": row.amount_kop},
                    )
                )
            if action == "cancel":
                self._tell_owner_in("withdrawal_cancelled", row)
            else:
                self._tell_customer_in(row, settings)
            return _view(row)

    def _tell_owner_in(self, kind: str, row: WithdrawalRequest) -> None:
        """The owner event of a request, queued in the caller's transaction (spec 4.14)."""
        event = OwnerEvent(
            kind=kind,
            subject_id=row.id,
            details=(
                ("Пользователь", str(row.account_id)),
                ("Сумма", rubles_text(row.amount_kop)),
                ("Способ", render(f"payout_method_{row.method}")),
            ),
        )
        self.ctx.port("outbox").queue_owner_in(event, f"{kind}:{row.id}")

    def _tell_customer_in(self, row: WithdrawalRequest, settings: ShopSettings | None) -> None:
        """The owner's decision to the customer, queued in the caller's transaction (4.14)."""
        if settings is None:
            raise ValueError("the owner's decision needs the shop settings for its notice")
        notice = withdrawal_notice(settings, _view(row))
        outbox = self.ctx.port("outbox")
        outbox.queue_customer_in(str(row.account_id), notice, f"withdrawal_decided:{row.id}")

    def _annul(
        self, payment_id: str, customer_id: str, level: int, comment: str, actor: str
    ) -> None:
        now = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            account = self.payments._account(session, customer_id)
            order = _locked_order(session, payment_id)
            entries = journal_entries_in(session, order.id)
            accrual = next(
                (
                    e
                    for e in entries
                    if e.kind == ACCRUAL_KIND[e.journal]
                    and e.customer_id == str(account.id)
                    and e.level == level
                ),
                None,
            )
            if accrual is None:
                raise NotFound("Начисление не найдено.")
            entry = annul(accrual, entries, comment=comment, actor=actor)
            if entry is not None and write_journal_in(session, [entry], now):
                session.add(
                    Audit(
                        action="referral_annulment",
                        target=order.id,
                        reason=(entry.comment or "")[:500],
                        details={
                            "actor": actor,
                            "customer_id": str(account.id),
                            "level": level,
                            "amount_kop": entry.amount_kop,
                        },
                    )
                )

    def _own(self, s: ShopScope) -> None:
        if s != self.ctx.scope:
            raise NotFound("Пользователь не найден.")


def make(ctx: StandaloneContext) -> StandaloneReferrals:
    """The `Referrals` of the installation."""
    return StandaloneReferrals(ctx)
