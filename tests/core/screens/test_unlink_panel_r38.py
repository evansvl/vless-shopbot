"""Row 3.8, review of 7198499: an unlink the panel cannot take.

The port raises `TemporaryFailure` when the panel is down and nothing was sent, and `Conflict`
code panel_review_required when the panel's data needs checking before anything is sent
(contract `an_unlink_the_panel_cannot_take_sends_nothing`). The core says which, from texts a
tenant can override, keeps the devices and does not let Telegram repeat the press later.
"""

from __future__ import annotations

import pytest

from vless_shopbot_core.errors import Conflict
from vless_shopbot_core.texts import TEXTS

from .fixture import LIMITED_SID, Fixture
from .runner import ERROR_TITLE, open_world, play
from .test_subscriptions import DEVICES_PATH, labels, last_screen, state

CONFIRM = (("press", "Отключить все"), ("press", "Подтвердить отключение"))
NAV = ["⬅️ Назад", "🏠 Главное меню"]


@pytest.fixture
async def world(memory_screens):
    opened = await open_world(memory_screens, Fixture())
    try:
        yield opened
    finally:
        await opened.close()


@pytest.mark.parametrize(
    ("fault", "key"),
    [("down", "devices_panel_unavailable"), ("review", "devices_unlink_review")],
)
async def test_an_unlink_the_panel_cannot_take_is_reported_and_keeps_the_devices(world, fault, key):
    await play(world, DEVICES_PATH)
    await world.harness.panel_fault(world.scope, fault)
    screen = last_screen(await play(world, CONFIRM, errors=True))
    assert TEXTS[key].default in screen["text"], screen["text"]
    assert "Отвязка не отправлена" in screen["text"]
    assert labels(screen)[-2:] == NAV
    assert len(state(world).devices[LIMITED_SID]) == 2
    await world.harness.panel_fault(world.scope, None)
    # The devices screen behind «Назад» lists both again; the same choice goes through now.
    back = last_screen(await play(world, (("press", "Назад"),)))
    assert sum(label.startswith("🔓") for label in labels(back)) == 2
    await play(world, CONFIRM)
    assert state(world).devices[LIMITED_SID] == []


def test_the_panel_review_text_is_not_the_outage_text():
    """Data on review is not «временно недоступна» (review of 7198499, item 2)."""
    review = TEXTS["devices_unlink_review"].default
    assert "временно" not in review and "недоступна" not in review


async def test_another_refusal_of_the_unlink_is_not_called_a_panel_review(world, monkeypatch):
    """Only panel_review_required is the review text; a port that refuses for another reason
    (here a hold the backend did not map to `retention`) shows its own refusal."""
    await play(world, DEVICES_PATH)
    panel = world.harness.backends(world.scope).panel

    async def held(*args, **kwargs):
        raise Conflict("Удаление VPN-подписки требует проверки.", "subscription_held")

    monkeypatch.setattr(panel, "remove_devices", held)
    screen = last_screen(await play(world, CONFIRM, errors=True))
    assert ERROR_TITLE in screen["text"] and "Удаление VPN-подписки" in screen["text"]
    assert TEXTS["devices_unlink_review"].default not in screen["text"]
