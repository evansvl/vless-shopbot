"""Harness hooks of settings (row 2.1): the stored settings of the standard shop."""

from __future__ import annotations

from typing import TYPE_CHECKING

from shop_bot.standalone import settings as standalone
from vless_shopbot_core.settings import leaves
from vless_shopbot_core.testing import data

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "settings", "2.1"


async def seed(shop: Shop) -> None:
    """Stores the settings of the standard shop (`testing.data.settings()`)."""
    settings = data.settings()
    dumped = settings.model_dump()
    values: dict[str, object] = {}
    for leaf in leaves(type(settings)):
        value = dumped
        for part in leaf.path.split("."):
            value = value[part]
        values["shop." + leaf.path] = value
    await shop.ctx.run(standalone.write_values, shop.ctx, values)


async def store_raw_setting(shop: Shop, path: str, value: object) -> None:
    """Writes the value of a dotted `ShopSettings` path where standalone keeps it, unchecked."""
    await shop.ctx.run(standalone.write_raw, shop.ctx, "shop." + path, value)
