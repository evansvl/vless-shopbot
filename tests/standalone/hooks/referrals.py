"""Harness hooks of referrals and withdrawals (row 2.6)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import pending

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "referrals", "2.6"


async def seed(shop: Shop) -> None:
    """Referral levels and withdrawal methods of the standard shop."""


async def credit_referral(shop: Shop, customer_id: str, amount_kop: int) -> None:
    """A referral reward on the customer's referral balance."""
    raise pending(AREA, ROW, "credit_referral")


async def decide_withdrawal(
    shop: Shop, withdrawal_id: str, action: str, reason: str | None = None
) -> None:
    """The owner marks a withdrawal request paid or rejects it (`paid` or `reject`)."""
    raise pending(AREA, ROW, "decide_withdrawal")


async def annul_referral(
    shop: Shop, payment_id: str, customer_id: str, level: int, comment: str
) -> None:
    """The owner annuls the referral accrual of one payment and level."""
    raise pending(AREA, ROW, "annul_referral")
