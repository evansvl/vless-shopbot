"""Fake referral screen, payout details and withdrawal requests (spec 4.14).

Accruals and reversals are written where payments succeed and are refunded (`payments`);
here are the screen, the details, the hold and the decisions, all by `money.referrals`.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

from ...errors import InvalidInput, NotFound
from ...models import (
    PayoutDetailsHint,
    PayoutMethod,
    ReferralInfo,
    ReferralLevel,
    ShopScope,
    WithdrawalFlag,
    WithdrawalRequest,
)
from ...money.referrals import (
    ACCRUAL_KIND,
    JournalEntry,
    RewardSource,
    WithdrawalAction,
    annul,
    decide_withdrawal,
    earned_by_level,
    withdrawal_flags,
    withdrawal_hold,
)
from ...payout_details import payout_hint
from ...render import withdrawal_notice
from .ledgers import Ledgers
from .state import Sent, ShopState


class ReferralPorts(Ledgers):
    async def info(self, s: ShopScope, customer_id: str) -> ReferralInfo:
        """Own code, levels with invited counts and earnings, balances (spec 4.14)."""
        shop = self._shop(s, "info")
        customer = self._customer(shop, customer_id)
        settings = shop.settings.referrals
        earned = earned_by_level(self._journal(shop), customer_id)
        levels, invited = [], {customer_id}
        for number, percent in enumerate(settings.levels, start=1):
            invited = {c.id for c in shop.customers.values() if c.referred_by_id in invited}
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
            bonus_balance_kop=self._bonus_balance(shop, customer_id),
            referral_balance_kop=self._referral_balance(shop, customer_id),
            welcome_percent=settings.welcome_percent,
        )

    async def payout_details(self, s: ShopScope, customer_id: str) -> list[PayoutDetailsHint]:
        """Hints of saved details, never the details themselves (spec 4.14)."""
        shop = self._shop(s, "payout_details")
        self._customer(shop, customer_id)
        return [
            PayoutDetailsHint(method=method, hint=hint, updated_at=updated)  # type: ignore[arg-type]
            for (owner, method), (_, hint, updated) in sorted(shop.payout.items())
            if owner == customer_id
        ]

    async def save_payout_details(
        self, s: ShopScope, customer_id: str, method: PayoutMethod, details: str
    ) -> PayoutDetailsHint:
        """Checks and keeps the details of an enabled method (spec 4.14)."""
        shop = self._shop(s, "save_payout_details")
        self._customer(shop, customer_id)
        if method not in shop.settings.referrals.withdrawal.methods:
            raise InvalidInput("Этот способ вывода недоступен.", "withdrawal_method_disabled")
        hint = payout_hint(method, details)
        updated: datetime = self._now
        before = shop.payout.get((customer_id, method))
        if before is not None and updated <= before[2]:
            # Each save gets its own time, as in Postgres: a request checks it (row 3.11).
            updated = before[2] + timedelta(microseconds=1)
        shop.payout[(customer_id, method)] = (details, hint, updated)
        return PayoutDetailsHint(method=method, hint=hint, updated_at=updated)

    async def withdrawal(self, s: ShopScope, customer_id: str) -> WithdrawalRequest | None:
        """The pending request, or else the latest one (spec 4.14)."""
        shop = self._shop(s, "withdrawal")
        self._customer(shop, customer_id)
        own = [w for owner, w in shop.withdrawals.values() if owner == customer_id]
        pending = [w for w in own if w.status == "pending"]
        return (pending or own or [None])[-1]

    async def request_withdrawal(
        self,
        s: ShopScope,
        customer_id: str,
        method: PayoutMethod,
        amount_kop: int,
        details_seen: datetime,
        request_key: str,
    ) -> WithdrawalRequest:
        """Holds the amount and creates a pending request; one at a time (spec 4.14)."""
        shop = self._shop(s, "request_withdrawal")

        def make() -> WithdrawalRequest:
            self._customer(shop, customer_id)
            saved = shop.payout.get((customer_id, method))
            withdrawal_id = self._id("withdrawal")
            hold = withdrawal_hold(
                customer_id=customer_id,
                withdrawal_id=withdrawal_id,
                method=method,
                amount_kop=amount_kop,
                balance_kop=self._referral_balance(shop, customer_id),
                settings=shop.settings.referrals.withdrawal,
                has_details=saved is not None,
                details_updated_at=saved[2] if saved is not None else None,
                details_seen=details_seen,
                has_pending=any(
                    owner == customer_id and w.status == "pending"
                    for owner, w in shop.withdrawals.values()
                ),
            )
            assert saved is not None
            request = WithdrawalRequest(
                id=withdrawal_id,
                method=method,
                amount_kop=amount_kop,
                status="pending",
                details_hint=saved[1],
                created_at=self._now,
                flags=self._flags(shop, customer_id),
            )
            self._write_journal(shop, [hold])
            shop.withdrawals[request.id] = (customer_id, request)
            self._tell_owner(shop, "withdrawal_requested", request)
            return request

        return self._once(shop, "request_withdrawal", request_key, make)

    async def cancel_withdrawal(
        self, s: ShopScope, customer_id: str, withdrawal_id: str, request_key: str
    ) -> WithdrawalRequest:
        """pending → cancelled with a release of the hold (spec 4.14)."""
        shop = self._shop(s, "cancel_withdrawal")

        def make() -> WithdrawalRequest:
            self._customer(shop, customer_id)
            row = shop.withdrawals.get(withdrawal_id)
            if row is None or row[0] != customer_id:
                raise NotFound("Заявка не найдена.")
            cancelled = self._decide(shop, withdrawal_id, "cancel", None)
            self._tell_owner(shop, "withdrawal_cancelled", cancelled)
            return cancelled

        return self._once(shop, "cancel_withdrawal", request_key, make)

    def _flags(self, shop: ShopState, customer_id: str) -> tuple[WithdrawalFlag, ...]:
        """Hints for the owner from the payments that accrued to the requester (spec 4.14)."""
        accrued: dict[str, int] = {}
        for e in self._journal(shop):
            if e.customer_id == customer_id and e.kind == ACCRUAL_KIND[e.journal]:
                assert e.payment_id is not None
                accrued[e.payment_id] = accrued.get(e.payment_id, 0) + e.amount_kop
        sources = []
        for payment_id, reward in accrued.items():
            row = shop.payments.get(payment_id)
            if row is None:
                continue  # a made-up reward of `credit_referral`
            sources.append(
                RewardSource(
                    invitee_id=row.customer_id,
                    payer_tg_user_id=row.payment.payer_tg_user_id,
                    paid_at=row.paid_at or row.payment.created_at,
                    reward_kop=reward,
                    refunded=any(pid == payment_id for pid, _ in shop.refund_events),
                )
            )
        return withdrawal_flags(
            requester_tg_user_id=shop.customers[customer_id].tg_user_id,
            sources=sources,
            now=self._now,
        )

    def _decide(
        self, shop: ShopState, withdrawal_id: str, action: WithdrawalAction, reason: str | None
    ) -> WithdrawalRequest:
        """pending → paid, rejected or cancelled by `decide_withdrawal` (spec 4.14)."""
        customer_id, request = shop.withdrawals[withdrawal_id]
        decision = decide_withdrawal(
            request.status,
            action,
            customer_id=customer_id,
            withdrawal_id=withdrawal_id,
            amount_kop=request.amount_kop,
            reason=reason,
            decided_reason=request.reason,
        )
        if decision.repeat:
            return request
        decided = replace(
            request,
            status=decision.status,
            decided_at=self._now,
            reason=reason if action == "reject" else None,
        )
        self._write_journal(shop, [decision.entry])
        shop.withdrawals[withdrawal_id] = (customer_id, decided)
        return decided

    def owner_decides_withdrawal(
        self, s: ShopScope, withdrawal_id: str, action: WithdrawalAction, reason: str | None
    ) -> WithdrawalRequest:
        """The owner's «Выплачено» or «Отказ» (spec 4.14); not a port: web panel or cabinet."""
        shop = self._shop(s)
        if withdrawal_id not in shop.withdrawals:
            raise NotFound("Заявка не найдена.")
        decided = self._decide(shop, withdrawal_id, action, reason)
        self._tell_customer(s, shop.withdrawals[withdrawal_id][0], decided)
        return decided

    def _tell_owner(self, shop: ShopState, kind: str, request: WithdrawalRequest) -> None:
        """The owner event of a request, queued with the change itself (spec 4.14)."""
        key = f"{kind}:{request.id}"
        self._once(shop, "to_owner", key, lambda: shop.sent.append(Sent("owner", key, kind)))

    def _tell_customer(self, s: ShopScope, customer_id: str, request: WithdrawalRequest) -> None:
        """The decision's notice, once per request; it may fail after the decision (`fail_next`
        of `to_customer`), and the owner's retry of the same decision sends it."""
        shop = self._shop(s, "to_customer")
        key = f"withdrawal_decided:{request.id}"
        message = withdrawal_notice(shop.settings, request)
        self._once(
            shop,
            "to_customer",
            key,
            lambda: shop.sent.append(Sent(customer_id, key, message.text)),
        )

    def owner_annuls(
        self, s: ShopScope, payment_id: str, customer_id: str, level: int, comment: str
    ) -> None:
        """The owner annuls one accrual (spec 4.14 `referral-reversals`); not a port."""
        shop = self._shop(s)
        entries = self._journal(shop, payment_id)
        accrual = next(
            (
                e
                for e in entries
                if e.kind == ACCRUAL_KIND[e.journal]
                and e.customer_id == customer_id
                and e.level == level
            ),
            None,
        )
        if accrual is None:
            raise NotFound("Начисление не найдено.")
        self._write_journal(shop, [annul(accrual, entries, comment=comment, actor="owner")])

    def credit_referral(self, s: ShopScope, customer_id: str, amount_kop: int) -> None:
        """A reward on the referral balance from a made-up payment of an invited customer."""
        shop = self._shop(s)
        self._customer(shop, customer_id)
        entry = JournalEntry(
            journal="referral",
            kind="reward",
            customer_id=customer_id,
            amount_kop=amount_kop,
            level=1,
            payment_id=self._id("example-payment"),
        )
        self._write_journal(shop, [entry])
