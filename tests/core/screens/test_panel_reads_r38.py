"""/start, «Бонусы» and the connect screens read the shop, never the panel (row 3.8).

The old bot refreshed panel facts only where a choice depended on them and read its local
projection elsewhere: /start asked for no panel refresh and pushed nothing, «Бонусы» and
«Подключить» read the saved subscription. The core has no panel refresh on entry at all; this
pins that these screens make no `PanelBackend` call (sync, devices, removal) and queue no
message, so a refresh or a push cannot creep into them unnoticed.
"""

from __future__ import annotations

import pytest

from vless_shopbot_core.testing.fakes.delivery import DeliveryPorts
from vless_shopbot_core.testing.fakes.subscriptions import SubscriptionPorts

from .fixture import Fixture
from .runner import open_world, play

PANEL = ("request_sync", "devices", "remove_devices")
OUTBOX = ("to_customer", "to_owner")


@pytest.fixture
def calls(monkeypatch) -> list[str]:
    """Names of the panel and outbox calls the screens make."""
    made: list[str] = []
    for owner, names in ((SubscriptionPorts, PANEL), (DeliveryPorts, OUTBOX)):
        for name in names:
            original = getattr(owner, name)

            async def spy(self, *args, _name=name, _original=original, **kwargs):
                made.append(_name)
                return await _original(self, *args, **kwargs)

            monkeypatch.setattr(owner, name, spy)
    return made


@pytest.fixture
async def world(memory_screens):
    opened = await open_world(memory_screens, Fixture())
    try:
        yield opened
    finally:
        await opened.close()


async def test_start_makes_no_panel_call_and_no_push(world, calls):
    await play(world, (("send", "/start"),))
    assert calls == []


async def test_bonuses_read_no_panel(world, calls):
    await play(world, (("send", "/start"), ("press", "Бонусы"), ("press", "Реферальная")))
    assert calls == []


async def test_connect_and_qr_read_no_panel(world, calls):
    await play(world, (("send", "/subscriptions"), ("press", "Стандартный")))
    calls.clear()
    recorded = await play(world, (("press", "Подключить"), ("press", "QR")))
    assert any(c["method"] == "photo" for step in recorded for c in step["calls"])
    assert calls == []
