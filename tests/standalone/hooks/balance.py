"""Harness hooks of the main balance (row 2.6)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import pending

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "balance", "2.6"


async def seed(shop: Shop) -> None:
    """The balance settings of the standard shop (off; topups from 100 ₽ when on)."""


async def topup_shortfall(shop: Shop, payment_id: str) -> int:
    """`balance_shortfall_kop` of a topup payment."""
    raise pending(AREA, ROW, "topup_shortfall")


async def refund_to_balance(shop: Shop, payment_id: str, amount_kop: int, refund_id: str) -> None:
    """The owner refunds part of a balance payment back to the balance."""
    raise pending(AREA, ROW, "refund_to_balance")


async def adjust_balance(
    shop: Shop, customer_id: str, delta_kop: int, comment: str, ref: str
) -> None:
    """The owner changes a customer's balance by hand, with a comment."""
    raise pending(AREA, ROW, "adjust_balance")
