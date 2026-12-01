"""Harness hooks of the support desk (row 3.6a)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import pending

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "support", "3.6a"


async def seed(shop: Shop) -> None:
    """Nothing to seed by default."""


async def close_ticket(shop: Shop, ticket_id: str) -> None:
    """The team closes the ticket."""
    raise pending(AREA, ROW, "close_ticket")
