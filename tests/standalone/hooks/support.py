"""Harness hooks of the support desk (row 3.6a): the owner answers and closes in the web panel."""

from __future__ import annotations

from typing import TYPE_CHECKING

from shop_bot.port.configuration import Configuration
from shop_bot.standalone.support import SupportInbox

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "support", "3.6a"
OWNER = "owner"
"""The actor of the owner's answers in the web panel (made up)."""
TOKEN = "1234567890:" + "e" * 35
"""A made-up bot token: an answer is refused while the installation has none."""


def inbox(shop: Shop) -> SupportInbox:
    return SupportInbox(shop.ctx)


async def seed(shop: Shop) -> None:
    """Nothing to seed by default."""


async def close_ticket(shop: Shop, ticket_id: str) -> None:
    """The team closes the ticket."""
    await shop.ctx.run(inbox(shop).close, ticket_id, OWNER)


async def answer_ticket(shop: Shop, ticket_id: str, body: str) -> None:
    """The team answers the ticket from a configured installation (it has a bot token)."""

    def work() -> None:
        Configuration(shop.ctx.db).update({"telegram_bot_token": TOKEN})
        inbox(shop).reply(ticket_id, body, OWNER)

    await shop.ctx.run(work)
