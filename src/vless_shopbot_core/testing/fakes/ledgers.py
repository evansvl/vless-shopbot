"""Journals of the fake shop: the money rules decide, this module only stores their rows.

Each write keeps only the rows an `INSERT … ON CONFLICT DO NOTHING` would insert
(`money.balance.unrecorded`, `money.referrals.fresh`), as spec 3.3 asks of the tables.
"""

from __future__ import annotations

from collections.abc import Iterable

from ...models import LedgerEntry, PaymentKind
from ...money.balance import BalanceEntry, balance_of, unrecorded
from ...money.bonuses import BonusEntry, bonus_balance
from ...money.referrals import JournalEntry, fresh, referral_balance
from .state import Base, PaymentRow, Row, ShopState

# Statuses of a payment that succeeded at some point (spec 4.5).
PAID = frozenset({"succeeded", "refunded", "charged_back"})


class Ledgers(Base):
    def _row[E](self, entry: E) -> Row[E]:
        return Row(entry, self._id("entry"), self._now)

    def _write_balance(
        self, shop: ShopState, entries: Iterable[BalanceEntry | None]
    ) -> tuple[BalanceEntry, ...]:
        recorded = (row.entry.key for row in shop.balance_rows)
        written = unrecorded((e for e in entries if e is not None), recorded)
        shop.balance_rows.extend(self._row(e) for e in written)
        return written

    def _write_bonus(
        self, shop: ShopState, entries: Iterable[BonusEntry | None]
    ) -> tuple[BonusEntry, ...]:
        recorded = (row.entry.key for row in shop.bonus_rows)
        written = unrecorded((e for e in entries if e is not None), recorded)
        shop.bonus_rows.extend(self._row(e) for e in written)
        return written

    def _write_journal(
        self, shop: ShopState, entries: Iterable[JournalEntry | None]
    ) -> tuple[JournalEntry, ...]:
        written = fresh(self._journal(shop), (e for e in entries if e is not None))
        shop.journal_rows.extend(self._row(e) for e in written)
        return written

    @staticmethod
    def _journal(shop: ShopState, payment_id: str | None = None) -> list[JournalEntry]:
        return [
            row.entry
            for row in shop.journal_rows
            if payment_id is None or row.entry.payment_id == payment_id
        ]

    @staticmethod
    def _balance(shop: ShopState, customer_id: str) -> int:
        return balance_of(r.entry for r in shop.balance_rows if r.entry.customer_id == customer_id)

    def _bonus_balance(self, shop: ShopState, customer_id: str) -> int:
        spends = bonus_balance(
            r.entry for r in shop.bonus_rows if r.entry.customer_id == customer_id
        )
        referral = sum(
            e.amount_kop
            for e in self._journal(shop)
            if e.journal == "bonus" and e.customer_id == customer_id
        )
        return spends + referral

    def _referral_balance(self, shop: ShopState, customer_id: str) -> int:
        return referral_balance(self._journal(shop), customer_id)

    def _ledger_entries(self, shop: ShopState, customer_id: str) -> list[LedgerEntry]:
        """Rows of «История операций»: balance_ledger and bonus_ledger (spec 4.13)."""
        out = [
            LedgerEntry(
                id=r.id,
                account="balance",
                kind=r.entry.kind,
                amount_kop=r.entry.amount_kop,
                created_at=r.at,
                payment_id=r.entry.payment_id,
            )
            for r in shop.balance_rows
            if r.entry.customer_id == customer_id
        ]
        out += [
            LedgerEntry(
                id=r.id,
                account="bonus",
                kind=r.entry.kind,
                amount_kop=r.entry.amount_kop,
                created_at=r.at,
                payment_id=r.entry.payment_id,
            )
            for r in shop.bonus_rows
            if r.entry.customer_id == customer_id
        ]
        out += [
            LedgerEntry(
                id=r.id,
                account="bonus",
                kind=r.entry.kind,
                amount_kop=r.entry.amount_kop,
                created_at=r.at,
                payment_id=r.entry.payment_id,
            )
            for r in shop.journal_rows
            if r.entry.journal == "bonus" and r.entry.customer_id == customer_id
        ]
        return out

    @staticmethod
    def _paid_kinds(shop: ShopState, customer_id: str) -> list[PaymentKind]:
        return [
            row.payment.kind
            for row in shop.payments.values()
            if row.customer_id == customer_id and row.payment.status in PAID
        ]

    @staticmethod
    def _customer_payments(shop: ShopState, customer_id: str) -> list[PaymentRow]:
        return [row for row in shop.payments.values() if row.customer_id == customer_id]
