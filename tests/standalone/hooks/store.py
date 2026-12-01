"""Harness hooks of customers, catalog, subscriptions, promos, storefront, legal (row 2.2)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from vless_shopbot_core.models import Promo

from . import pending

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "store", "2.2"


async def seed(shop: Shop) -> None:
    """Tariffs (`testing.data.TARIFFS`), the trial and published documents of the standard shop."""


async def close_sales(shop: Shop) -> None:
    """The storefront stops selling (for example maintenance on)."""
    raise pending(AREA, ROW, "close_sales")


async def deactivate_bot(shop: Shop) -> None:
    """The shop's bot is marked as not working."""
    raise pending(AREA, ROW, "deactivate_bot")


async def add_promo(shop: Shop, promo: Promo) -> None:
    """A promo code of the shop without usage limits."""
    raise pending(AREA, ROW, "add_promo")


async def reassign_subscription(shop: Shop, subscription_id: str, customer_id: str) -> None:
    """The owner moves a subscription, with its payments, to another customer."""
    raise pending(AREA, ROW, "reassign_subscription")
