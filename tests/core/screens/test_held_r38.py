"""Row 3.8, commit 4d: a held subscription, an open link rotation and a paid order on review.

The core reads `Subscription.retention`, `Subscription.rotation` and `Payment.review`
fail-closed (design-3.8-regressions.md §4): any retention but "none" (an unknown one too) shows
the held card with support and «Назад» only and never asks the panel; an open rotation hides
«Сбросить ссылку» and the unlinks; the buttons of an older screen are refused before any port
call; a paid order the backend sent to review says so instead of «подключаем VPN».
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from vless_shopbot_core.texts import TEXTS

from .fixture import LIMITED_SID, Fixture
from .runner import ERROR_TITLE, World, open_world
from .test_balance import PAY_BALANCE, balance_on, fund, to_order
from .test_info_promo import press, screen
from .test_payments import PAID, latest_payment, to_quote
from .test_purchase import no_error

CARD = "Стандартный"
HIDDEN_ON_HOLD = (
    "Подключить подписку",
    "Продлить",
    "Устройства",
    "Докупить устройство",
    "Повысить тариф",
    "Понизить тариф",
    "Сбросить ссылку",
)
UNLINKS = ("Отключить: ", "Отключить все", "Сбросить ссылку")
REVIEW = TEXTS["order_paid_review"].default
IN_PROGRESS = TEXTS["rotation_in_progress"].default
HELD_TEXT = {
    "pending": TEXTS["retention_pending"].default,
    "in_flight": TEXTS["retention_in_flight"].default,
    "review": TEXTS["retention_review"].default,
    "archived": TEXTS["retention_archived"].default,
    "example-unknown": TEXTS["retention_review"].default,  # fail-closed: read as a review
}
OLD_BUTTON_IDS = ["revoke_one", "revoke_all", "revoke_confirm", "rotate", "rotate_confirm"]
NAV = ["⬅️ Назад", "🏠 Главное меню"]
ROTATION_TEXT = {
    "pending": TEXTS["rotation_pending"].default,
    "review": TEXTS["rotation_review"].default,
}


@pytest.fixture
async def world(memory_screens):
    opened = await open_world(memory_screens, Fixture())
    try:
        yield opened
    finally:
        await opened.close()


def platform(world: World):
    return world.backend.platform


def set_subscription(world: World, **changes) -> None:
    shop = platform(world).state(world.scope)
    owner, sub = shop.subscriptions[LIMITED_SID]
    shop.subscriptions[LIMITED_SID] = (owner, replace(sub, **changes))


def forbid(world: World, monkeypatch, *methods: str) -> list[str]:
    """Every call of these port methods is recorded; a test asserts the list stays empty."""
    called: list[str] = []
    for name in methods:
        original = getattr(platform(world), name)

        async def record(*args, _name=name, _original=original, **kwargs):
            called.append(_name)
            return await _original(*args, **kwargs)

        monkeypatch.setattr(platform(world), name, record)
    return called


async def open_card(world: World) -> None:
    from .test_info_promo import send

    await send(world, "/subscriptions")
    await press(world, CARD)
    no_error(world)


# The card and the devices of a held subscription (§4.1, §4.2)


@pytest.mark.parametrize("state", list(HELD_TEXT))
async def test_a_held_card_shows_the_state_and_offers_support_only(world, monkeypatch, state):
    """test_retention_display[held]: the tariff, «Архив» or «На проверке», the retention text;
    no link, no renewal, no devices, no tariff change and no «Сбросить ссылку»."""
    set_subscription(world, retention=state)
    called = forbid(world, monkeypatch, "devices", "connection", "subscription_extras")
    await open_card(world)
    text, labels = screen(world)
    status = "Архив" if state == "archived" else "На проверке"
    assert f"Тариф: Стандартный\nСостояние: {status}" in text, text
    assert HELD_TEXT[state] in text, text
    assert "Трафик" not in text and "Действует" not in text, text
    assert not any(hidden in label for label in labels for hidden in HIDDEN_ON_HOLD), labels
    assert labels[-2:] == NAV and all("поддержк" in b or "связи" in b for b in labels[:-2]), labels
    assert called == []


@pytest.mark.parametrize("state", list(HELD_TEXT))
async def test_held_devices_never_ask_the_panel(world, monkeypatch, state):
    """An old «Устройства» of a held subscription: the retention text and «Назад», no list."""
    await open_card(world)
    set_subscription(world, retention=state)
    called = forbid(world, monkeypatch, "devices", "remove_devices", "subscription_extras")
    await press(world, "Устройства", last_screen=False)
    text, labels = screen(world)
    assert HELD_TEXT[state] in text, text
    assert labels == NAV, labels
    assert called == []


# An open «Сбросить ссылку» (§4.1, §4.2)


@pytest.mark.parametrize("rotation", ["pending", "review"])
async def test_an_open_rotation_hides_the_reset_and_says_why(world, rotation):
    """test_v7_device_parity[rotation]: the card without «Сбросить ссылку», with the line."""
    set_subscription(world, rotation=rotation)
    await open_card(world)
    text, labels = screen(world)
    assert ROTATION_TEXT[rotation] in text, text
    assert not any("Сбросить ссылку" in label for label in labels), labels
    assert any("Подключить подписку" in label for label in labels), labels


@pytest.mark.parametrize("rotation", ["pending", "review"])
async def test_devices_during_a_rotation_keep_the_list_without_unlinks(world, rotation):
    """test_panel_freshness_display[None], [review]: the devices stay listed and refreshable;
    no unlink and no second reset while the first one runs or waits for the owner."""
    await world.harness.add_device(world.scope, LIMITED_SID, "example-hwid-1")
    set_subscription(world, rotation=rotation)
    await open_card(world)
    await press(world, "Устройства")
    text, labels = screen(world)
    assert ROTATION_TEXT[rotation] in text, text
    assert not any(label.startswith(UNLINKS) or u in label for label in labels for u in UNLINKS)
    assert any("Обновить список" in label for label in labels), labels


# Buttons of an older screen (§4.3)


async def _old_screens(world: World) -> None:
    """The card, the devices with one device and both confirmations, before the hold."""
    await world.harness.add_device(world.scope, LIMITED_SID, "example-hwid-1")
    await open_card(world)
    await press(world, "Устройства")
    await press(world, "Отключить: ")
    await press(world, "Назад")
    await press(world, "Сбросить ссылку")


@pytest.mark.parametrize("hold", ["retention", "rotation"])
@pytest.mark.parametrize(
    "button",
    [
        "Отключить: ",
        "Отключить все",
        "Подтвердить отключение",
        "Сбросить ссылку",
        "Подтвердить сброс",
    ],
    ids=OLD_BUTTON_IDS,
)
async def test_old_change_buttons_are_refused_before_the_port(world, monkeypatch, hold, button):
    await _old_screens(world)
    if hold == "retention":
        set_subscription(world, retention="review")
    else:
        set_subscription(world, rotation="pending")
    called = forbid(world, monkeypatch, "remove_devices", "request_new_link")
    await press(world, button, last_screen=False)
    text, _ = screen(world)
    expected = HELD_TEXT["review"] if hold == "retention" else IN_PROGRESS
    assert ERROR_TITLE in text and expected in text, text
    assert called == []


@pytest.mark.parametrize("hold", ["retention", "rotation"])
async def test_an_old_connect_gives_no_link_and_no_qr(world, monkeypatch, hold):
    await open_card(world)
    await press(world, "Подключить подписку")
    if hold == "retention":
        set_subscription(world, retention="archived")
    else:
        set_subscription(world, rotation="review")
    called = forbid(world, monkeypatch, "connection")
    await press(world, "Подключить подписку", last_screen=False)
    text, labels = screen(world)
    assert TEXTS["connect_unavailable"].default in text and "https://" not in text, text
    assert not any("QR" in label for label in labels), labels
    sent = len(world.session.calls)
    await press(world, "QR-код подключения", last_screen=False)
    assert ERROR_TITLE in screen(world)[0]
    assert not any(type(call).__name__ == "SendPhoto" for call in world.session.calls[sent:])
    assert called == []


STABLE = {
    "renew": f"a:renew:{LIMITED_SID}",
    "upgrade": f"a:upgrade:{LIMITED_SID}",
    "downgrade": f"a:downgrade:{LIMITED_SID}",
    "extra_devices": f"a:extra_devices:{LIMITED_SID}",
    "reminder": f"notice:renew:{LIMITED_SID}",
}


@pytest.mark.parametrize("state", ["pending", "archived", "example-unknown"])
@pytest.mark.parametrize("button", list(STABLE))
async def test_old_purchase_buttons_of_a_held_subscription_show_the_held_card(
    world, monkeypatch, state, button
):
    """The card's stable buttons and a reminder's «Продлить» (review of 578503e, item 1): a held
    subscription gets its held card at once, not tariffs, periods and methods first."""
    from .test_purchase import tap

    await open_card(world)
    set_subscription(world, retention=state)
    called = forbid(world, monkeypatch, "tariffs", "quote")
    await tap(world, STABLE[button])
    text, labels = screen(world)
    assert HELD_TEXT[state] in text and ERROR_TITLE not in text, text
    assert labels[-2:] == NAV, labels
    assert called == []


async def test_a_purchase_started_before_the_hold_stops_at_the_next_step(world, monkeypatch):
    """«Продлить» pressed, then the subscription is held: the next step refuses before a quote."""
    await open_card(world)
    await press(world, "Продлить")
    _, labels = screen(world)
    set_subscription(world, retention="review")
    called = forbid(world, monkeypatch, "quote")
    await press(world, labels[0], last_screen=False)
    text, _ = screen(world)
    assert ERROR_TITLE in text and HELD_TEXT["review"] in text, text
    assert called == []


@pytest.mark.parametrize("rotation", ["pending", "review"])
async def test_a_link_rotation_does_not_block_a_renewal(world, rotation):
    from .test_purchase import tap

    await open_card(world)
    set_subscription(world, rotation=rotation)
    await tap(world, STABLE["renew"])
    text = no_error(world)
    assert IN_PROGRESS not in text and HELD_TEXT["review"] not in text, text


# A paid order on review (§4.4)


def on_review(world: World, monkeypatch) -> None:
    """The backend marks every payment of the customer as sent to review."""
    original = platform(world).for_payer

    async def for_payer(*args, **kwargs):
        found = await original(*args, **kwargs)
        return None if found is None else replace(found, review=True)

    monkeypatch.setattr(platform(world), "for_payer", for_payer)


async def test_a_link_order_on_review_says_so_not_preparing(memory_screens, monkeypatch):
    """Review beats the pending settlement and the link still being prepared."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await to_quote(world)
        await press(world, "Создать заказ")
        payment = await latest_payment(world)
        await world.harness.provider_paid(world.scope, payment.id)
        on_review(world, monkeypatch)
        original = platform(world).request_check

        async def pending(*args, **kwargs):
            checked = await original(*args, **kwargs)
            settlement = checked.settlement
            if settlement is not None:
                checked = replace(checked, settlement=replace(settlement, state="pending"))
            return checked

        monkeypatch.setattr(platform(world), "request_check", pending)
        await press(world, "Проверить оплату")
        text = no_error(world)
        assert REVIEW in text and not any(paid in text for paid in PAID), text
    finally:
        await world.close()


async def test_a_balance_order_on_review_says_so(memory_screens, monkeypatch):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await fund(world, 20_000)
        await to_order(world)
        on_review(world, monkeypatch)
        await press(world, PAY_BALANCE)
        text = no_error(world)
        assert REVIEW in text and not any(paid in text for paid in PAID), text
    finally:
        await world.close()


async def test_a_topup_paid_order_on_review_says_so(memory_screens, monkeypatch):
    """«Пополнить и оплатить»: the topup is credited, its order went to review."""
    from .test_purchase import merchant

    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await to_order(world)
        await press(world, await merchant(world))
        await press(world, "и оплатить")
        topup = await latest_payment(world)
        await world.harness.provider_paid(world.scope, topup.id)
        original = platform(world).then_paid

        async def then_paid(*args, **kwargs):
            found = await original(*args, **kwargs)
            return None if found is None else replace(found, review=True)

        monkeypatch.setattr(platform(world), "then_paid", then_paid)
        await press(world, "Проверить оплату")
        text = no_error(world)
        assert "Баланс пополнен на " in text and REVIEW in text, text
        assert not any(paid in text for paid in PAID), text
    finally:
        await world.close()


async def test_a_topup_on_review_says_received_not_credited(memory_screens, monkeypatch):
    """A topup the backend sent to review (row 3.8, review of 7198499): the money is received
    and waits for the owner, so the order says so instead of «Баланс пополнен»."""
    from .test_purchase import merchant

    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await to_order(world)
        await press(world, await merchant(world))
        await press(world, "и оплатить")
        topup = await latest_payment(world)
        await world.harness.provider_paid(world.scope, topup.id)
        on_review(world, monkeypatch)
        await press(world, "Проверить оплату")
        text = no_error(world)
        assert REVIEW in text and "Баланс пополнен" not in text, text
    finally:
        await world.close()


@pytest.mark.parametrize("method", ["stars", "merchant"])
async def test_a_new_payment_on_review_gets_no_invoice_and_no_link(
    memory_screens, monkeypatch, method
):
    """Review is restrictive before payment too (review of 578503e, item 2): no stars invoice
    is sent, no provider link asked for, no «Оплатить»."""
    from .test_payments import invoices
    from .test_purchase import merchant

    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await to_quote(world, "Звёзды Telegram" if method == "stars" else await merchant(world))
        original = platform(world).open

        async def open_on_review(*args, **kwargs):
            return replace(await original(*args, **kwargs), review=True)

        monkeypatch.setattr(platform(world), "open", open_on_review)
        called = forbid(world, monkeypatch, "request_invoice", "claim_stars_invoice")
        await press(world, "Создать заказ")
        text, labels = screen(world)
        assert TEXTS["order_payment_review"].default in text, text
        assert not any("Оплатить" in label or "Проверить" in label for label in labels), labels
        assert invoices(world) == [] and called == []
    finally:
        await world.close()


# The main menu and the list (review of 578503e, item 3)


def set_any(world: World, sid: str, **changes) -> None:
    shop = platform(world).state(world.scope)
    owner, sub = shop.subscriptions[sid]
    shop.subscriptions[sid] = (owner, replace(sub, **changes))


async def subscription_labels(world: World) -> list[str]:
    from .test_info_promo import send

    await send(world, "/subscriptions")
    return screen(world)[1]


@pytest.mark.parametrize(("state", "shown"), [("archived", "Архив"), ("pending", "На проверке")])
async def test_the_list_shows_a_held_subscription_by_its_state_not_its_days(world, state, shown):
    before = await subscription_labels(world)
    set_any(world, LIMITED_SID, retention=state)
    labels = await subscription_labels(world)
    [held] = [label for label in labels if "Стандартный" in label]
    assert held.endswith(f"({shown})"), held
    assert [label for label in labels if "Стандартный" not in label] == [
        label for label in before if "Стандартный" not in label
    ]


async def menu_text(world: World) -> str:
    from .test_info_promo import send

    await send(world, "/start")
    return no_error(world)


async def test_the_menu_counts_only_subscriptions_that_are_not_held(world):
    from .fixture import SECOND_SID

    assert "Ещё подписок: 1" in await menu_text(world)
    set_any(world, SECOND_SID, retention="archived")
    text = await menu_text(world)
    assert "Подписка действует до 15.01.2027" in text and "Ещё подписок" not in text, text


@pytest.mark.parametrize(
    ("states", "shown"),
    [
        (("archived", "archived"), "Архив"),
        (("review", "review"), "На проверке"),
        (("archived", "pending"), "На проверке"),  # one still on review: not «Архив»
    ],
    ids=["archived", "review", "mixed"],
)
async def test_a_menu_with_only_held_subscriptions_shows_their_state(world, states, shown):
    from .fixture import SECOND_SID

    set_any(world, LIMITED_SID, retention=states[0])
    set_any(world, SECOND_SID, retention=states[1])
    text = await menu_text(world)
    assert "действует до" not in text, text
    assert TEXTS["menu_held"].default.format(status=shown) in text, text
