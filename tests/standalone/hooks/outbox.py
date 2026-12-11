"""Harness hooks of the outbox (row 2.4)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from shop_bot.port.configuration import Configuration
from shop_bot.standalone.outbox import ACCEPTED, KIND
from vless_shopbot_core.testing.contracts import Sent
from vless_shopbot_infrastructure.db import Job

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "outbox", "2.4"
OWNER_CHAT = 7_000_000_001
"""Telegram ID of the standard shop's first admin, where owner events go (fake)."""


async def seed(shop: Shop) -> None:
    """The admin chat of the standard shop, where owner events go."""
    await shop.ctx.run(
        lambda: Configuration(shop.ctx.db).update({"admin_telegram_id": str(OWNER_CHAT)})
    )


async def sent(shop: Shop) -> list[Sent]:
    """Messages the outbox accepted, in order: to a customer id or to "owner"."""

    def read() -> list[Sent]:
        with shop.ctx.transaction() as session:
            rows = session.scalars(
                select(Job).where(Job.kind == KIND).order_by(ACCEPTED, Job.id)
            ).all()
            return [
                Sent("owner", p["request_key"], p["event"]["kind"])
                if p["to"] == "owner"
                else Sent(p["customer_id"], p["request_key"], p["text"])
                for p in (row.payload for row in rows)
            ]

    return await shop.ctx.run(read)
