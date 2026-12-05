"""Row 3.10 on the core app: the main balance section, its history, topups and paying from it.

Spec 4.13 and 8.3 «баланс». The `*_flow` functions take any `ScreenBackend`;
tests/standalone/screens/test_balance_standalone.py runs them on Postgres.
"""

from __future__ import annotations

from datetime import timedelta

from vless_shopbot_core.texts import TEXTS

from .fixture import Fixture
from .runner import World, open_world
from .test_info_promo import ports, press, screen, send
from .test_purchase import no_error

BALANCE = "Баланс"
HISTORY = "История операций"
EMPTY = TEXTS["balance_history_empty"].default


# Helpers


async def balance_on(world: World) -> None:
    await world.harness.store_raw_setting(world.scope, "balance.enabled", True)


async def fund(world: World, amount_kop: int, ref: str = "adj_example_1") -> None:
    """The owner's manual adjustment: money on the balance without a payment (spec 4.13)."""
    customer_id = world.seeded.customer_id
    await world.harness.adjust_balance(world.scope, customer_id, amount_kop, "Тест", ref)


async def balance_kop(world: World) -> int:
    account = await ports(world).balance.account(world.scope, world.seeded.customer_id)
    return account.balance_kop


def menu_labels(world: World) -> list[str]:
    return screen(world)[1]


# Flows for every backend


async def balance_section_flow(backend) -> None:
    """The section is in the menu when the balance is on, or off with money left (spec 4.13)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await send(world, "/start")
        assert not any(BALANCE in label for label in menu_labels(world))
        await balance_on(world)
        await send(world, "/start")
        assert "👛 Баланс" in menu_labels(world)
        await press(world, BALANCE)
        text, labels = screen(world)
        assert "На балансе: 0,00 ₽" in no_error(world), text
        assert labels[0] == "💳 История операций", labels
        await press(world, HISTORY)
        assert EMPTY in no_error(world)
        # Off with money left: the section stays, without «Пополнить».
        await fund(world, 12_345)
        await world.harness.store_raw_setting(world.scope, "balance.enabled", False)
        await send(world, "/start")
        await press(world, BALANCE)
        text, labels = screen(world)
        assert "На балансе: 123,45 ₽" in text
        assert TEXTS["topup_disabled"].default in text
        assert not any("Пополнить" in label for label in labels), labels
    finally:
        await world.close()


async def history_pages_flow(backend) -> None:
    """«История операций»: 10 a page, newest first, «Далее» and «Предыдущие» (spec 4.13)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        for n in range(1, 13):
            await fund(world, n * 100, f"adj_example_{n}")
            await world.harness.advance(timedelta(minutes=1))
        await send(world, "/start")
        await press(world, BALANCE)
        await press(world, HISTORY)
        text, labels = screen(world)
        no_error(world)
        assert text.count("Корректировка") == 10, text
        assert "+12,00 ₽" in text and "+3,00 ₽" in text and "+2,00 ₽" not in text
        assert text.index("+12,00 ₽") < text.index("+3,00 ₽")
        assert any("Далее" in label for label in labels), labels
        assert not any("Предыдущие" in label for label in labels)
        await press(world, "Далее")
        text, labels = screen(world)
        assert text.count("Корректировка") == 2, text
        assert "+2,00 ₽" in text and "+1,00 ₽" in text
        assert not any("Далее" in label for label in labels)
        await press(world, "Предыдущие")
        text, _ = screen(world)
        assert text.count("Корректировка") == 10 and "+12,00 ₽" in text
    finally:
        await world.close()


# Memory backend


async def test_balance_section(memory_screens):
    await balance_section_flow(memory_screens)


async def test_history_pages(memory_screens):
    await history_pages_flow(memory_screens)
