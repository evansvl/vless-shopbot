"""Logic of the subscription screens (row 3.3) on the memory backend, beyond the snapshots.

Ownership of the subscription behind a button, repeated taps of the link reset, the owner's
unlink ban, bulk removal and pages of devices, a subscription without a device limit, the
optional `SubscriptionExtrasSource` port, the claim of an imported subscription and temporary
failures of the panel.
"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import timedelta

import pytest
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from vless_shopbot_core.conversations import STATE_KEY, VERSION
from vless_shopbot_core.errors import TemporaryFailure
from vless_shopbot_core.models import Device, Subscription, TgUser
from vless_shopbot_core.texts import render

from .fixture import LIMITED_SID, NOW, SECOND_SID, UID, Fixture
from .runner import ERROR_TITLE, World, open_world, play

DEVICES_PATH = (
    ("send", "/subscriptions"),
    ("press", "Стандартный"),
    ("press", "Устройства"),
)


@pytest.fixture
async def world(memory_screens):
    opened = await open_world(memory_screens, Fixture())
    try:
        yield opened
    finally:
        await opened.close()


def texts(recorded: list[dict]) -> list[str]:
    return [call.get("text") or "" for step in recorded for call in step["calls"]]


def last_screen(recorded: list[dict]) -> dict:
    return [c for c in recorded[-1]["calls"] if c["method"] in ("send", "edit")][-1]


def labels(call: dict) -> list[str]:
    return [cell["text"] for row in call["keyboard"] or [] for cell in row]


def state(world: World):
    return world.backend.platform.state(world.scope)


async def press_foreign(world: World, action: str, data: dict) -> list[dict]:
    """A menu button of this customer that names data of another one (a forged state)."""
    key = StorageKey(bot_id=world.bot.id, chat_id=UID, user_id=UID)
    token = "forgedtoken12345"
    entry = {"a": action, "d": data, "x": time.time() + 3600}
    stored = await world.app.storage.get_data(key)
    shop = dict(stored.get(STATE_KEY) or {"v": VERSION, "menu": {}, "input": None})
    shop["menu"] = {**shop.get("menu", {}), token: entry}
    await world.app.storage.update_data(key, {STATE_KEY: shop})
    world.session.calls.append(_FakeMarkup(token))
    world.session.message_ids.append(1)
    return await play(world, (("press", "forged"),), errors=True)


class _FakeMarkup:
    """A recorded message whose only button is the forged one (for `press`)."""

    def __init__(self, token: str):
        button = InlineKeyboardButton(text="forged", callback_data="m:" + token)
        self.reply_markup = InlineKeyboardMarkup(inline_keyboard=[[button]])


async def test_a_subscription_of_another_customer_is_not_found(world):
    platform = world.backend.platform
    other = await world.harness.backends(world.scope).customers.touch(
        world.scope, TgUser(id=UID + 1, first_name="Другой"), None
    )
    platform.state(world.scope).subscriptions["foreign"] = (
        other.id,
        Subscription(
            id="foreign",
            seq=1,
            status="active",
            is_trial=False,
            started_at=NOW,
            expires_at=NOW + timedelta(days=30),
            tariff_id="standard",
            tariff_title="Стандартный",
            device_limit=4,
        ),
    )
    platform.state(world.scope).links["foreign"] = "https://vpn.example.test/sub/foreign"
    for action, data in (
        ("subscription", {"sid": "foreign"}),
        ("connect", {"sid": "foreign"}),
        ("devices", {"sid": "foreign"}),
        ("rotate", {"sid": "foreign", "key": "tg:x:1:rotate"}),
        ("revoke", {"sid": "foreign", "hwids": ["d1-phone"]}),
    ):
        recorded = await press_foreign(world, action, data)
        assert "Страница не найдена" in texts(recorded)[-1], (action, texts(recorded))
    assert platform.state(world.scope).links["foreign"].endswith("/foreign")


async def test_a_second_tap_of_the_reset_confirmation_resets_once(world):
    await play(
        world,
        (*DEVICES_PATH, ("press", "Сбросить ссылку"), ("press", "Подтвердить сброс")),
    )
    after_first = state(world).links[LIMITED_SID]
    await play(world, (("repeat", "Подтвердить сброс"),))
    assert state(world).links[LIMITED_SID] == after_first
    assert after_first.endswith("-2")
    # A new confirmation screen is a new request.
    await play(world, (("repeat", "Сбросить ссылку"), ("press", "Подтвердить сброс")))
    assert state(world).links[LIMITED_SID].endswith("-3")


async def test_unlink_ban_keeps_the_devices(memory_screens):
    world = await open_world(memory_screens, Fixture(unlink_blocked=True))
    try:
        recorded = await play(
            world,
            (*DEVICES_PATH, ("press", "Отключить все"), ("press", "Подтвердить отключение")),
            errors=True,
        )
        screen = last_screen(recorded)
        assert ERROR_TITLE in screen["text"] and "ограничена владельцем" in screen["text"]
        assert labels(screen) == ["⬅️ Назад", "🏠 Главное меню"]
        assert len(state(world).devices[LIMITED_SID]) == 2
    finally:
        await world.close()


async def test_all_devices_are_removed_and_a_repeat_changes_nothing(world):
    await play(
        world, (*DEVICES_PATH, ("press", "Отключить все"), ("press", "Подтвердить отключение"))
    )
    assert state(world).devices[LIMITED_SID] == []
    recorded = await play(
        world, (("repeat", "Подтвердить отключение"), ("press", "Обновить статус"))
    )
    assert "Активных устройств нет." in last_screen(recorded)["text"]
    assert not [label for label in labels(last_screen(recorded)) if "Отключить" in label]


async def test_devices_come_five_per_page(world):
    state(world).devices[LIMITED_SID] = [
        Device(hwid=f"hwid-{n}", platform="Android", model=f"Телефон {n}") for n in range(1, 8)
    ]
    recorded = await play(world, DEVICES_PATH)
    first = last_screen(recorded)
    assert [label for label in labels(first) if label.startswith("🔓")] == [
        f"🔓 Отключить: Телефон {n}" for n in range(1, 6)
    ]
    assert "⬆️ Далее" in labels(first) and "⬇️ Предыдущие" not in labels(first)
    recorded = await play(world, (("press", "Далее"),))
    second = last_screen(recorded)
    assert "Телефон 6\nТелефон 7" in second["text"]
    assert "⬇️ Предыдущие" in labels(second) and "⬆️ Далее" not in labels(second)
    # «Отключить все» takes every device, not only the page.
    recorded = await play(world, (("press", "Отключить все"),))
    assert "Выбрано устройств: 7." in last_screen(recorded)["text"]


async def test_a_subscription_without_a_device_limit(world):
    recorded = await play(world, (("send", "/subscriptions"), ("press", "Для семьи")))
    card = last_screen(recorded)
    assert "Устройств: Без ограничения" in card["text"]
    assert "📱 Устройства" not in labels(card) and "🔗 Сбросить ссылку" in labels(card)
    assert "⬇️ Понизить тариф" in labels(card) and "⬆️ Повысить тариф" not in labels(card)
    recorded = await play(world, (("press", "Сбросить ссылку"), ("press", "Подтвердить")))
    assert state(world).links[SECOND_SID].endswith("-2")
    recorded = await play(world, (("press", "Обновить статус"),))
    assert last_screen(recorded)["text"].startswith("<b>Универсальный</b>")


async def test_qr_code_is_sent_as_a_photo(world):
    recorded = await play(
        world,
        (
            ("send", "/subscriptions"),
            ("press", "Стандартный"),
            ("press", "Подключить подписку"),
            ("press", "QR-код подключения"),
        ),
    )
    photo = recorded[-1]["calls"][-1]
    assert photo == {
        "method": "photo",
        "filename": "vpn-qr.png",
        "caption": "QR-код подключения.",
        "keyboard": None,
    }


async def test_one_subscription_opens_its_card_and_back_lists_it(memory_screens):
    world = await open_world(memory_screens, Fixture())
    try:
        del state(world).subscriptions[SECOND_SID]
        recorded = await play(world, (("send", "/subscriptions"),))
        assert last_screen(recorded)["text"].startswith("<b>Стандартный</b>")
        recorded = await play(world, (("press", "Назад"),))
        assert "Выберите подписку." in last_screen(recorded)["text"]
    finally:
        await world.close()


async def test_without_the_extras_port_the_card_has_no_panel_lines(memory_screens):
    harness = memory_screens.harness
    plain = harness.backends
    harness.backends = lambda s: replace(plain(s), extras=None)
    world = await open_world(memory_screens, Fixture())
    try:
        recorded = await play(
            world, (("send", "/subscriptions"), ("press", "Стандартный"), ("press", "Устройства"))
        )
        card, devices = (
            [c for c in step["calls"] if c["method"] == "edit"][-1] for step in recorded[1:]
        )
        assert "Трафик" not in card["text"] and "Данные панели" not in card["text"]
        assert devices["text"].endswith("Лимит: 3\nТелефон\nНоутбук")
    finally:
        await world.close()


async def test_a_sent_old_link_is_claimed_where_the_capability_exists(world):
    recorded = await play(world, (("send", "https://old.example/sub/abc"),))
    assert "Подписку по этой ссылке не нашли" in last_screen(recorded)["text"]
    for _ in range(4):
        await play(world, (("send", "vless://old-key@old.example:443"),))
    recorded = await play(world, (("send", "https://old.example/sub/abc"),))
    assert "Попытки на сегодня закончились" in last_screen(recorded)["text"]
    # Text that is not one link goes to the other screens (here: the main menu).
    recorded = await play(world, (("send", "привет https://old.example"),))
    assert "Попытки" not in last_screen(recorded)["text"]


async def test_no_claim_without_the_capability(memory_screens):
    memory_screens.platform._capabilities = frozenset({"promos"})
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        recorded = await play(world, (("send", "https://old.example/sub/abc"),))
        assert "Подписку по этой ссылке" not in last_screen(recorded)["text"]
        recorded = await play(world, (("send", "/subscriptions"),))
        assert labels(last_screen(recorded)) == [
            "➕ Добавить подписку",
            "⬅️ Назад",
            "🏠 Главное меню",
        ]
        assert state(world).claims == {}
    finally:
        await world.close()


async def test_the_claim_button_of_an_empty_list(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        recorded = await play(world, (("send", "/subscriptions"), ("press", "Привязать")))
        assert "Пришлите ссылку на старую подписку" in last_screen(recorded)["text"]
        recorded = await play(world, (("send", "не ссылка"),))
        assert "Подписку по этой ссылке не нашли" in last_screen(recorded)["text"]
    finally:
        await world.close()


async def test_a_panel_outage_reaches_the_webhook(world):
    await play(world, (("send", "/subscriptions"), ("press", "Стандартный")))
    await world.harness.fail_next(world.scope, "devices")
    with pytest.raises(TemporaryFailure):
        await play(world, (("press", "Устройства"),))


async def test_a_link_written_to_support_is_a_ticket_not_a_claim(world):
    # The memory shop can claim; the support section awaits the message, so it takes the link.
    await play(world, (("send", "/start"), ("press", "Поддержка")))
    recorded = await play(world, (("send", "https://old.example/sub/abc"),))
    assert "Подписку по этой ссылке" not in last_screen(recorded)["text"]
    tickets = await world.harness.backends(world.scope).support_desk.tickets(
        world.scope, world.seeded.customer_id
    )
    assert len(tickets) == 1
    assert state(world).claims == {}


async def test_list_names_get_their_number_when_they_repeat(world):
    owner, second = state(world).subscriptions[SECOND_SID]
    state(world).subscriptions[SECOND_SID] = (owner, replace(second, name="Стандартный"))
    recorded = await play(world, (("send", "/subscriptions"),))
    assert labels(last_screen(recorded))[:2] == [
        "🎫 Стандартный #1 (осталось 45 дней)",
        "🎫 Стандартный #2 (осталось 3 дня)",
    ]
    state(world).subscriptions[SECOND_SID] = (owner, replace(second, name=None))
    recorded = await play(world, (("send", "/subscriptions"),))
    assert labels(last_screen(recorded))[1] == "🎫 Подписка #2 (осталось 3 дня)"


# «Устройства» of the profile (plan 10.16, Б3): «Назад» leads back to the profile.

PROFILE_DEVICES = (("send", "/start"), ("press", "Профиль"), ("press", "Устройства"))


async def test_back_from_the_card_opened_from_the_profile_returns_to_the_profile(world):
    """One subscription: «Устройства» of the profile opens its card, «Назад» the profile."""
    del state(world).subscriptions[SECOND_SID]
    recorded = await play(world, PROFILE_DEVICES)
    assert "Стандартный" in last_screen(recorded)["text"]
    recorded = await play(world, (("press", "Назад"),))
    assert render("profile_title") in last_screen(recorded)["text"]


async def test_back_from_the_list_and_card_opened_from_the_profile_leads_to_the_profile(world):
    """Several subscriptions: card → «Назад» → the list → «Назад» → the profile."""
    recorded = await play(world, (*PROFILE_DEVICES, ("press", "Для семьи")))
    assert "Для семьи" in last_screen(recorded)["text"]
    recorded = await play(world, (("press", "Назад"),))
    assert render("subscriptions_choose") in last_screen(recorded)["text"]
    recorded = await play(world, (("press", "Назад"),))
    assert render("profile_title") in last_screen(recorded)["text"]


async def test_back_from_the_list_of_the_menu_still_leads_to_the_main_menu(world):
    recorded = await play(world, (("send", "/subscriptions"), ("press", "Назад")))
    assert render("profile_title") not in last_screen(recorded)["text"]
    assert any("Профиль" in label for label in labels(last_screen(recorded)))
