"""Harness hooks of the panel backend (row 2.4).

`shop.remnawave` is the fake panel (`fakes.RemoteServer`) behind `ctx.panel_transport`; `seed`
may replace both with a fake that speaks the API the panel client uses.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import pending

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "panel", "2.4"


async def seed(shop: Shop) -> None:
    """Panel URL, token and squads of the standard shop."""


async def add_device(shop: Shop, subscription_id: str, hwid: str) -> None:
    """The panel now lists a device of the subscription."""
    raise pending(AREA, ROW, "add_device")


async def sync_requests(shop: Shop) -> list[str]:
    """Subscription ids with a pending panel sync, one entry per queued sync."""
    raise pending(AREA, ROW, "sync_requests")
