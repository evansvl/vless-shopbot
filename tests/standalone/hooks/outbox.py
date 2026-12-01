"""Harness hooks of the outbox (row 2.4)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from vless_shopbot_core.testing.contracts import Sent

from . import pending

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "outbox", "2.4"


async def seed(shop: Shop) -> None:
    """The admin chat of the standard shop, where owner events go."""


async def sent(shop: Shop) -> list[Sent]:
    """Messages the outbox accepted, in order: to a customer id or to "owner"."""
    raise pending(AREA, ROW, "sent")
