"""Fake referral screen, payout details and withdrawal requests (spec 4.14).

Accruals by levels and their reversal are money rules of row 1.7 (`contracts.TODO_1_7`). Here
the referral balance only grows through `MemoryHarness.credit_referral` and moves by hold and
release of a withdrawal.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime

from ...errors import Conflict, InsufficientFunds, InvalidInput, NotFound, Stale
from ...models import (
    PayoutDetailsHint,
    PayoutMethod,
    ReferralInfo,
    ReferralLevel,
    ShopScope,
    WithdrawalRequest,
)
from .state import Base, ShopState


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def payout_hint(method: PayoutMethod, details: str) -> str:
    """Checks the details and returns the hint shown in the bot, or raises `InvalidInput`."""
    text = " ".join(details.split())
    if method == "card":
        digits = re.sub(r"[ -]", "", text)
        if not (digits.isdigit() and 16 <= len(digits) <= 19 and _luhn(digits)):
            raise InvalidInput("Номер карты указан неверно.")
        return f"•••• {digits[-4:]}"
    if method == "sbp":
        match = re.fullmatch(r"(\+7[\d ()-]{10,16})\s+(\S.*)", text)
        phone = re.sub(r"\D", "", match.group(1)) if match else ""
        if match is None or len(phone) != 11:
            raise InvalidInput("Укажите телефон в формате +7 и банк.")
        return f"{match.group(2)}, •••• {phone[-4:]}"
    if method == "usdt_trc20":
        if not re.fullmatch(r"T[1-9A-HJ-NP-Za-km-z]{33}", text):
            raise InvalidInput("Адрес USDT TRC20 указан неверно.")
    elif not re.fullmatch(r"[A-Za-z0-9_-]{48}|-?\d:[0-9a-fA-F]{64}", text):
        raise InvalidInput("Адрес TON указан неверно.")
    return f"{text[:4]}…{text[-4:]}"


class ReferralPorts(Base):
    def _referral_balance(self, shop: ShopState, customer_id: str) -> int:
        return sum(amount for _, amount in shop.referral_ledger.get(customer_id, []))

    def _referral_entry(self, shop: ShopState, customer_id: str, kind: str, amount: int) -> None:
        shop.referral_ledger.setdefault(customer_id, []).append((kind, amount))

    async def info(self, s: ShopScope, customer_id: str) -> ReferralInfo:
        """Own code, levels with invited counts and balances; earned sums come in 1.7."""
        shop = self._shop(s, "info")
        customer = self._customer(shop, customer_id)
        settings = shop.settings.referrals
        levels, invited = [], {customer_id}
        for number, percent in enumerate(settings.levels, start=1):
            invited = {c.id for c in shop.customers.values() if c.referred_by_id in invited}
            levels.append(ReferralLevel(level=number, percent=percent, invited=len(invited)))
        bonus = sum(e.amount_kop for e in shop.bonus_ledger.get(customer_id, []))
        return ReferralInfo(
            ref_code=customer.ref_code,
            levels=tuple(levels),
            payout="withdrawal" if settings.withdrawal.enabled else "bonus",
            bonus_balance_kop=bonus,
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
            raise InvalidInput("Этот способ вывода недоступен.")
        hint = payout_hint(method, details)
        updated: datetime = self._now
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
        request_key: str,
    ) -> WithdrawalRequest:
        """Holds the amount and creates a pending request; one at a time (spec 4.14)."""
        shop = self._shop(s, "request_withdrawal")

        def make() -> WithdrawalRequest:
            self._customer(shop, customer_id)
            if any(
                owner == customer_id and w.status == "pending"
                for owner, w in shop.withdrawals.values()
            ):
                raise Conflict("Заявка на вывод уже в работе.", "withdrawal_pending")
            saved = shop.payout.get((customer_id, method))
            if saved is None:
                raise InvalidInput("Сначала привяжите реквизиты.")
            if amount_kop < shop.settings.referrals.withdrawal.min_kop.for_method(method):
                raise InvalidInput("Сумма меньше минимальной для этого способа.")
            balance = self._referral_balance(shop, customer_id)
            if balance < amount_kop:
                raise InsufficientFunds(amount_kop - balance)
            request = WithdrawalRequest(
                id=self._id("withdrawal"),
                method=method,
                amount_kop=amount_kop,
                status="pending",
                details_hint=saved[1],
                created_at=self._now,
            )
            self._referral_entry(shop, customer_id, "hold", -amount_kop)
            shop.withdrawals[request.id] = (customer_id, request)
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
            request = row[1]
            if request.status != "pending":
                raise Stale()
            cancelled = replace(request, status="cancelled", decided_at=self._now)
            self._referral_entry(shop, customer_id, "release", request.amount_kop)
            shop.withdrawals[withdrawal_id] = (customer_id, cancelled)
            return cancelled

        return self._once(shop, "cancel_withdrawal", request_key, make)
