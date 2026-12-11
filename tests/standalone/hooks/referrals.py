"""Harness hooks of referrals and withdrawals (row 2.6)."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import select

from shop_bot.standalone.balance import write_journal_in
from shop_bot.standalone.referrals import StandaloneReferrals
from vless_shopbot_core.errors import NotFound
from vless_shopbot_core.money.referrals import JournalEntry
from vless_shopbot_infrastructure.db import Account, Order, Quote, uid

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "referrals", "2.6"

OWNER = "owner"
"""The actor of the owner's decisions in the web panel (made up)."""
EXAMPLE_INVITED_TG = 900_000_001
"""Telegram id of the made-up invited customer whose payments `credit_referral` stands for."""


def ports(shop: Shop) -> StandaloneReferrals:
    """The shop's referral port with the owner's operations."""
    return StandaloneReferrals(shop.ctx)


async def seed(shop: Shop) -> None:
    """Referral levels and withdrawal methods of the standard shop come with its settings."""


async def credit_referral(shop: Shop, customer_id: str, amount_kop: int) -> None:
    """A reward on the referral balance from a made-up topup of a made-up invited customer.

    The topup is only the row the reward refers to (`payment_id`): no checkout, no credit.
    """

    def work() -> None:
        now = shop.ctx.clock.now()
        with shop.ctx.transaction() as session:
            account = session.get(Account, int(customer_id))
            if account is None:
                raise NotFound("Пользователь не найден.")
            invited = session.scalar(
                select(Account).where(Account.telegram_id == EXAMPLE_INVITED_TG)
            )
            if invited is None:
                invited = Account(telegram_id=EXAMPLE_INVITED_TG, telegram_username="example")
                session.add(invited)
                session.flush()
            quote = Quote(
                account_id=invited.id,
                snapshot={"action": "topup", "total": "0.01", "currency": "RUB"},
                expires_at=now,
            )
            session.add(quote)
            session.flush()
            order = Order(
                id=uid(),
                account_id=invited.id,
                quote_id=quote.id,
                idempotency_key="example:" + uid(),
                status="credited",
                amount=Decimal(amount_kop) / 100,
                currency="RUB",
                created_at=now,
                kind="topup",
            )
            session.add(order)
            session.flush()
            entry = JournalEntry(
                journal="referral",
                kind="reward",
                customer_id=str(account.id),
                amount_kop=amount_kop,
                level=1,
                payment_id=order.id,
            )
            write_journal_in(session, [entry], now)

    await shop.ctx.run(work)


async def decide_withdrawal(
    shop: Shop, withdrawal_id: str, action: str, reason: str | None = None
) -> None:
    """The owner marks a withdrawal request paid or rejects it (`paid` or `reject`)."""
    await ports(shop).decide(shop.scope, withdrawal_id, action, reason, OWNER)  # type: ignore[arg-type]


async def annul_referral(
    shop: Shop, payment_id: str, customer_id: str, level: int, comment: str
) -> None:
    """The owner annuls the referral accrual of one payment and level."""
    await ports(shop).annul(shop.scope, payment_id, customer_id, level, comment, OWNER)
