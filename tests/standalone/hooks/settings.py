"""Harness hooks of settings (row 2.1): the stored settings of the standard shop."""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import pending

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "settings", "2.1"


async def seed(shop: Shop) -> None:
    """Stores the settings of the standard shop (`testing.data.settings()`)."""


async def store_raw_setting(shop: Shop, path: str, value: object) -> None:
    """Writes the value of a dotted `ShopSettings` path where standalone keeps it, unchecked."""
    raise pending(AREA, ROW, "store_raw_setting")
