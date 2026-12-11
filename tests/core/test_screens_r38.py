"""Row 3.8, commit 4a: screen rules of the old bot's tests on the core screens (memory ports).

Free-days targets and the explicit choice, the awaited code ended by the main menu, the escaped
email of the profile and the owner's connection instructions.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from vless_shopbot_core.models import Promo
from vless_shopbot_core.texts import TEXTS, render

from .screens.fixture import (
    LIMITED_SID,
    NOW,
    PROMO_CODE,
    SECOND_SID,
    Fixture,
    MemoryScreens,
    SubscriptionSeed,
)
from .screens.runner import World, callback_update, message_update, open_world

DAYS_CODE = "DAYS7"
EXPIRED_SID = "9007199254740999"
ERROR_TITLE = TEXTS["error_title"].default


async def send(world: World, text: str) -> None:
    await world.app.feed(world.bot, message_update(world, text))


async def press(world: World, label: str) -> None:
    data, message_id = world.session.find(label)
    await world.app.feed(world.bot, callback_update(world, data, message_id))


def screen(world: World) -> tuple[str, list[str]]:
    for call in reversed(world.session.calls):
        text = getattr(call, "text", None)
        if text is not None:
            markup = getattr(call, "reply_markup", None)
            rows = markup.inline_keyboard if markup is not None else []
            return text, [button.text for row in rows for button in row]
    raise AssertionError("nothing was shown")


async def expiries(world: World) -> dict[str, object]:
    ports = world.harness.backends(world.scope)
    subs = await ports.subscriptions.list(world.scope, world.seeded.customer_id)
    return {sub.id: sub.expires_at for sub in subs}


async def days_code(world: World) -> None:
    promo = Promo(code=DAYS_CODE, reward_type="free_days", reward_days=7, tariff_id="standard")
    await world.harness.add_promo(world.scope, promo)


# Free days (old test_polished_flow: explicit target, targets of the shared eligibility)


async def test_free_days_go_only_to_the_subscription_picked_after_the_confirmation():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await days_code(world)
        before = await expiries(world)
        await send(world, "/promo")
        await send(world, DAYS_CODE)
        text, labels = screen(world)
        assert render("promo_choose_subscription") in text
        assert await expiries(world) == before  # nothing before a choice
        await press(world, "Универсальный")
        assert "Подписка: Универсальный" in screen(world)[0]
        assert await expiries(world) == before  # nothing before «Подтвердить»
        await press(world, "Подтвердить")
        assert render("promo_claimed") in screen(world)[0]
        after = await expiries(world)
        assert after[SECOND_SID] == before[SECOND_SID] + timedelta(days=7)
        assert after[LIMITED_SID] == before[LIMITED_SID]
    finally:
        await world.close()


async def test_free_days_offer_only_running_subscriptions_and_confirm_the_picked_id():
    backend = MemoryScreens()
    world = await open_world(backend, Fixture())
    try:
        expired = SubscriptionSeed(
            EXPIRED_SID,
            "standard",
            "Истёкший",
            NOW - timedelta(days=1),
            1,
            "https://vpn.example.test/sub/synthetic-expired",
        )
        await backend.add_subscription(world.scope, world.seeded.customer_id, expired)
        await days_code(world)
        await send(world, "/promo")
        await send(world, DAYS_CODE)
        labels = screen(world)[1]
        # Both running subscriptions, the expired one is not a target.
        assert labels[:2] == ["🎫 Стандартный", "🎫 Универсальный"]
        assert len([label for label in labels if label.startswith("🎫")]) == 2
        await press(world, "Стандартный")
        menu = await world.menu()
        [confirm] = [entry for entry in menu.values() if entry["a"] == "promo_apply"]
        assert confirm["d"] == {"code": DAYS_CODE, "sid": LIMITED_SID}
        before = await expiries(world)
        await press(world, "Подтвердить")
        after = await expiries(world)
        assert after[LIMITED_SID] == before[LIMITED_SID] + timedelta(days=7)
        assert after[EXPIRED_SID] == before[EXPIRED_SID]
    finally:
        await world.close()


async def test_a_single_running_subscription_is_confirmed_without_a_choice():
    backend = MemoryScreens()
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        for sid, days in ((LIMITED_SID, 30), (EXPIRED_SID, -1)):
            seed = SubscriptionSeed(
                sid,
                "standard",
                "Стандартный",
                NOW + timedelta(days=days),
                1,
                f"https://x.test/{sid}",
            )
            await backend.add_subscription(world.scope, world.seeded.customer_id, seed)
        await days_code(world)
        await send(world, "/promo")
        await send(world, DAYS_CODE)
        text, labels = screen(world)
        assert render("promo_choose_subscription") not in text
        assert "Подписка: Стандартный" in text and "🎟 Подтвердить" in labels
    finally:
        await world.close()


# The awaited code ends with the main menu (old test_polished_flow: promo waiting state)


async def test_the_main_menu_ends_the_awaited_code():
    world = await open_world(MemoryScreens(), Fixture())
    ports = world.harness.backends(world.scope)
    try:
        await send(world, "/promo")
        await press(world, "Главное меню")
        await send(world, PROMO_CODE)
        assert await ports.promos.active(world.scope, world.seeded.customer_id) is None
        assert render("promo_pending") not in screen(world)[0]
        await send(world, "/promo")
        await send(world, "/start")
        await send(world, PROMO_CODE)
        assert await ports.promos.active(world.scope, world.seeded.customer_id) is None
        # Without navigation the same code is taken: the bot did wait for it.
        await send(world, "/promo")
        await send(world, PROMO_CODE)
        active = await ports.promos.active(world.scope, world.seeded.customer_id)
        assert active is not None and active.code == PROMO_CODE
    finally:
        await world.close()


# Profile (old test_polished_flow: email stays plain text)


async def test_profile_shows_the_email_as_plain_text():
    backend = MemoryScreens()
    world = await open_world(backend, Fixture())
    try:
        state = backend.platform.state(world.scope)
        cid = world.seeded.customer_id
        state.customers[cid] = replace(state.customers[cid], email="<b>bad</b>&@example.test")
        await send(world, "/start")
        await press(world, "Профиль")
        text, labels = screen(world)
        assert "&lt;b&gt;bad&lt;/b&gt;&amp;@example.test" in text
        assert "<b>bad</b>" not in text
        assert render("profile_bonus") in text
        assert any("Реферальная" in label for label in labels)
    finally:
        await world.close()


# Connection instructions of the owner (old test_instance_terminology)


async def test_owner_connection_instructions_reach_the_connect_screen():
    world = await open_world(MemoryScreens(), Fixture())
    own = "Инструкция владельца: приложение VPN Example."
    try:
        await world.harness.store_raw_setting(
            world.scope, "texts.overrides", {"connect_instructions": own}
        )
        await send(world, "/start")
        await press(world, "Мои подписки")
        await press(world, "Стандартный")
        await press(world, "Подключить")
        text, labels = screen(world)
        assert own in text
        assert "https://vpn.example.test/sub/synthetic-limited" in text
        assert ERROR_TITLE not in text
    finally:
        await world.close()
