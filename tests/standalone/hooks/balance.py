"""Harness hooks of the main balance (row 2.6)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from shop_bot.standalone import settings as standalone
from shop_bot.standalone.balance import StandaloneBalance

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "balance", "2.6"

TOPUP_MIN_KOP = 10_000
"""The standard shop takes merchant topups from 100 ₽ (`contracts.Harness`)."""
OWNER = "owner"
"""The actor of the owner's actions in the web panel, as the journals record it."""


def ports(shop: Shop) -> StandaloneBalance:
    """The shop's balance port with the owner's operations."""
    return StandaloneBalance(shop.ctx)


async def seed(shop: Shop) -> None:
    """The balance settings of the standard shop (off; topups from 100 ₽ when on)."""
    await shop.ctx.run(
        standalone.write_raw, shop.ctx, "shop.payments.min_payment_kop", TOPUP_MIN_KOP
    )


async def topup_shortfall(shop: Shop, payment_id: str) -> int:
    """`balance_shortfall_kop` of a topup payment."""
    return await ports(shop).shortfall(shop.scope, payment_id)


async def refund_to_balance(shop: Shop, payment_id: str, amount_kop: int, refund_id: str) -> None:
    """The owner refunds part of a balance payment back to the balance."""
    await ports(shop).refund_to_balance(shop.scope, payment_id, amount_kop, refund_id, OWNER)


async def adjust_balance(
    shop: Shop, customer_id: str, delta_kop: int, comment: str, ref: str
) -> None:
    """The owner changes a customer's balance by hand, with a comment."""
    await ports(shop).adjust(shop.scope, customer_id, delta_kop, comment, ref, OWNER)
