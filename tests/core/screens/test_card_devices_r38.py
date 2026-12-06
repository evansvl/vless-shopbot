"""Subscription card, connection, QR and devices: rules the old bot's tests held (row 3.8, 4a).

The old Telegram app checked them in tests/port_reference and tests/test_port_*.py; here the same
rules run on the core screens over the memory backend: «Назад» from a single subscription's card,
the renewal button of an expired card, the escaped link without a preview, the QR drawn locally
for an owned subscription only, traffic that stays unknown, escaped device names read from the
panel each time, a forged unlink without its confirmation, a selection the panel saw change, and
no tariff change offered while the current tariff is not in the catalog.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest
from aiogram.methods import EditMessageText, SendPhoto
from aiogram.types import BufferedInputFile

from vless_shopbot_core.errors import Conflict
from vless_shopbot_core.models import Device, Subscription, SubscriptionExtras, TgUser

from .fixture import GIB, LIMITED_SID, NOW, SECOND_SID, UID, Fixture
from .runner import ERROR_TITLE, World, open_world, play
from .test_subscriptions import press_foreign

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
CARD_PATH = (("send", "/subscriptions"), ("press", "Стандартный"))
DEVICES_PATH = (*CARD_PATH, ("press", "Устройства"))


@pytest.fixture
async def world(memory_screens):
    opened = await open_world(memory_screens, Fixture())
    try:
        yield opened
    finally:
        await opened.close()


def state(world: World):
    return world.backend.platform.state(world.scope)


def last_screen(recorded: list[dict]) -> dict:
    return [c for c in recorded[-1]["calls"] if c["method"] in ("send", "edit")][-1]


def labels(call: dict) -> list[str]:
    return [cell["text"] for row in call["keyboard"] or [] for cell in row]


def raw_screen(world: World):
    """The last Bot API request that drew a screen, as sent (preview options, styles, urls)."""
    return [c for c in world.session.calls if isinstance(c, EditMessageText)][-1]


def photos(world: World) -> list[SendPhoto]:
    return [c for c in world.session.calls if isinstance(c, SendPhoto)]


def set_subscription(world: World, sid: str, **changes) -> None:
    owner, sub = state(world).subscriptions[sid]
    state(world).subscriptions[sid] = (owner, replace(sub, **changes))


# Navigation of a single subscription (test_owner_payment_ui.py)


async def test_one_subscription_back_opens_the_list_then_the_main_menu(world):
    del state(world).subscriptions[SECOND_SID]
    recorded = await play(world, (("send", "/subscriptions"),))
    assert last_screen(recorded)["text"].startswith("<b>Стандартный</b>")
    recorded = await play(world, (("press", "Назад"),))
    assert "Выберите подписку." in last_screen(recorded)["text"]
    recorded = await play(world, (("press", "Назад"),))
    menu = last_screen(recorded)
    # The main menu, not the card again.
    assert "Выберите подписку." not in menu["text"]
    assert not menu["text"].startswith("<b>Стандартный</b>")
    assert any("Мои подписки" in label for label in labels(menu))


# The card of an active and of an expired subscription (test_port_single_subscription_ui.py)


@pytest.mark.parametrize("expired", [False, True], ids=["active", "expired"])
async def test_the_card_offers_renewal_and_has_no_empty_rows(world, expired):
    if expired:
        set_subscription(world, LIMITED_SID, status="expired", expires_at=NOW - timedelta(days=400))
    recorded = await play(world, CARD_PATH)
    card = last_screen(recorded)
    assert any("Продлить" in label for label in labels(card))
    assert not any("Добавить подписку" in label for label in labels(card))
    markup = raw_screen(world).reply_markup
    assert markup is not None and all(row for row in markup.inline_keyboard)
    if expired:
        assert "Состояние: Срок истёк" in card["text"]


# «Подключить подписку» (test_service_v9.py)


async def test_connect_escapes_the_link_and_disables_the_preview(world):
    url = "https://vpn.example.test/synthetic?one=1&two=2"
    state(world).links[LIMITED_SID] = url
    await play(world, (*CARD_PATH, ("press", "Подключить подписку")))
    screen = raw_screen(world)
    assert screen.parse_mode == "HTML"
    assert "<code>https://vpn.example.test/synthetic?one=1&amp;two=2</code>" in screen.text
    assert "скопир" in screen.text.lower()
    assert screen.link_preview_options is not None and screen.link_preview_options.is_disabled
    buttons = [b for row in screen.reply_markup.inline_keyboard for b in row]
    qr = next(b for b in buttons if "QR-код" in b.text)
    opened = next(b for b in buttons if b.url == url)
    assert buttons.index(qr) < buttons.index(opened)
    assert qr.style == "primary" and opened.style is None


# QR code (test_v11_bot_features.py)


async def test_qr_is_a_local_png_for_an_owned_subscription_only(world):
    await play(world, (*CARD_PATH, ("press", "Подключить подписку"), ("press", "QR-код")))
    (photo,) = photos(world)
    assert isinstance(photo.photo, BufferedInputFile)
    assert photo.photo.data.startswith(PNG_MAGIC)
    assert photo.caption == "QR-код подключения."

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
    recorded = await press_foreign(world, "connection_qr", {"sid": "foreign"})
    texts = [call.get("text") or "" for step in recorded for call in step["calls"]]
    assert "Страница не найдена" in texts[-1]
    assert len(photos(world)) == 1


# Traffic of the panel's last report (test_v11_bot_features.py)


@pytest.mark.parametrize(
    "used, shown",
    [
        (None, "недоступен"),
        (-1, "недоступен"),
        (0, "0 Б"),
        (1023, "1023 Б"),
        (1024, "1,0 КиБ"),
        (GIB, "1,0 ГиБ"),
    ],
    ids=["unknown", "negative", "zero", "bytes", "kib", "gib"],
)
async def test_unknown_traffic_stays_unknown_and_zero_is_zero(world, used, shown):
    state(world).panel_reports[LIMITED_SID] = SubscriptionExtras(
        observed_at=NOW, traffic_bytes=used, traffic_limit_bytes=None
    )
    recorded = await play(world, CARD_PATH)
    card = last_screen(recorded)["text"]
    assert f"Трафик: {shown}\nЛимит трафика: недоступен" in card
    recorded = await play(world, (("press", "Устройства"),))
    assert f"Трафик: {shown}\n" in last_screen(recorded)["text"]


# Devices (test_v7_device_parity.py)


async def test_devices_show_escaped_panel_names_and_reread_the_panel(world):
    state(world).devices[LIMITED_SID] = [
        Device(hwid="d1", platform="Android", model="Телефон <новый>"),
        Device(hwid="d2", platform="iOS", model="Планшет"),
    ]
    state(world).panel_reports[LIMITED_SID] = SubscriptionExtras(
        observed_at=NOW, traffic_bytes=None, traffic_limit_bytes=None
    )
    recorded = await play(world, DEVICES_PATH)
    screen = last_screen(recorded)
    assert "Телефон &lt;новый&gt;\nПланшет" in screen["text"]
    assert "<новый>" not in screen["text"]
    assert "Трафик: недоступен" in screen["text"]
    refresh = next(
        cell
        for row in screen["keyboard"]
        for cell in row
        if cell["text"].endswith("Обновить список")
    )
    assert "hwids" not in (refresh["data"] or {})
    # The list is the panel's, read again: a name the panel no longer reports is gone.
    state(world).devices[LIMITED_SID] = [Device(hwid="d2", platform="iOS", model="Планшет")]
    recorded = await play(world, (("press", "Обновить список"),))
    screen = last_screen(recorded)
    assert "Телефон" not in screen["text"] and "Планшет" in screen["text"]


@pytest.mark.parametrize(
    "data",
    [
        {"sid": LIMITED_SID, "hwids": ["d1-phone"]},
        {"sid": LIMITED_SID, "hwids": ["d1-phone"], "key": 7},
        {"sid": LIMITED_SID, "key": "tg:example:1:revoke"},
        {"sid": LIMITED_SID, "hwids": "d1-phone", "key": "tg:example:1:revoke"},
    ],
    ids=["no-key", "key-not-text", "no-selection", "selection-not-a-list"],
)
async def test_an_unlink_without_its_confirmation_fails_closed(world, data):
    recorded = await press_foreign(world, "revoke", data)
    texts = [call.get("text") or "" for step in recorded for call in step["calls"]]
    assert "Страница не найдена" in texts[-1]
    assert [d.hwid for d in state(world).devices[LIMITED_SID]] == ["d1-phone", "d2-laptop"]


async def test_a_selection_the_panel_saw_change_is_refused_with_its_reason(memory_screens):
    """The port refuses a selection that changed after the bot checked it (standalone: the
    engine's `device_selection_changed`); the screen names it and nothing is removed."""
    harness = memory_screens.harness
    plain = harness.backends

    class ChangedPanel:
        def __init__(self, panel):
            self.panel = panel

        def __getattr__(self, name):
            return getattr(self.panel, name)

        async def remove_devices(self, s, subscription, hwids, bulk, request_key):
            raise Conflict(
                "Список устройств изменился. Обновите его и подтвердите действие заново.",
                "device_selection_changed",
            )

    harness.backends = lambda s: replace(plain(s), panel=ChangedPanel(plain(s).panel))
    world = await open_world(memory_screens, Fixture())
    try:
        recorded = await play(
            world,
            (*DEVICES_PATH, ("press", "Отключить: Телефон"), ("press", "Подтвердить отключение")),
            errors=True,
        )
        text = last_screen(recorded)["text"]
        assert ERROR_TITLE in text and "изменился" in text
        assert len(state(world).devices[LIMITED_SID]) == 2
    finally:
        await world.close()


# Tariff change without a known current tariff (test_v7_device_parity.py)


async def test_no_tariff_change_without_the_current_tariff_in_the_catalog(world):
    # No device limit: the memory catalog refuses `extra_devices` of an unknown tariff, while
    # standalone answers it with no tariffs (test_devices_panel_r38.py runs the card there).
    set_subscription(world, LIMITED_SID, tariff_id="hidden-product", device_limit=0)
    recorded = await play(world, CARD_PATH)
    card = labels(last_screen(recorded))
    assert any("Продлить" in label for label in card)
    assert not any("Повысить тариф" in label or "Понизить тариф" in label for label in card)
    # The stable buttons of an older card offer no tariff either.
    for action in ("upgrade", "downgrade"):
        recorded = await play(world, (("callback", f"a:{action}:{LIMITED_SID}"),))
        screen = last_screen(recorded)
        assert "Нет доступных тарифов." in screen["text"], action
        assert labels(screen) == ["⬅️ Назад", "🏠 Главное меню"], action
