"""Row 3.10 on the core app: the main balance section, its history, topups and paying from it.

Spec 4.13 and 8.3 «баланс». The `*_flow` functions take any `ScreenBackend`;
tests/standalone/screens/test_balance_standalone.py runs them on Postgres.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from vless_shopbot_core.bot.balance import parse_rubles
from vless_shopbot_core.texts import TEXTS

from .fixture import Fixture
from .runner import World, open_world
from .test_info_promo import ports, press, screen, send
from .test_payments import answers, invoices, latest_payment, paid_update, pre_checkout_update
from .test_purchase import merchant, no_error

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
        assert labels[:2] == ["➕ Пополнить", "💳 История операций"], labels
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


async def to_topup(world: World, amount: str) -> None:
    """«Баланс» → «Пополнить» → the amount; the methods screen."""
    await send(world, "/start")
    await press(world, BALANCE)
    await press(world, "Пополнить")
    assert "Введите сумму пополнения. Минимум:" in no_error(world)
    await send(world, amount)
    no_error(world)


async def topup_link_flow(backend) -> None:
    """«Пополнить» by link: the amount, the method, the order, «Проверить оплату» (spec 4.13)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await to_topup(world, "сто")
        # Not an amount: the bot asks again and keeps waiting.
        assert "Введите сумму пополнения" in no_error(world)
        await send(world, "500,5")
        text, labels = screen(world)
        assert "Итого: </b>500,50 ₽" in text, text
        method = await merchant(world)
        assert method in labels and "⭐ Звёзды Telegram" in labels, labels
        create = await press(world, method)
        payment = await latest_payment(world)
        assert (payment.kind, payment.method, payment.status) == ("topup", "merchant", "pending")
        assert payment.amount_kop == 50_050 and payment.then_pay_quote_id is None
        text, labels = screen(world)
        assert f"Заказ: {payment.id}" in text and "Итого: 500,50 ₽" in text, text
        assert labels[:2] == ["✔️ Оплатить", "🔄 Проверить оплату"], labels
        # A second tap and the same update again: the same topup.
        await press(world, method, last_screen=False)
        await world.app.feed(world.bot, create)
        assert (await latest_payment(world)).id == payment.id
        assert await balance_kop(world) == 0
        await world.harness.provider_paid(world.scope, payment.id)
        await press(world, "Проверить оплату")
        assert "Баланс пополнен на 500,50 ₽." in no_error(world)
        await press(world, "Проверить оплату", last_screen=False)
        assert await balance_kop(world) == 50_050
        await send(world, "/start")
        await press(world, BALANCE)
        assert "На балансе: 500,50 ₽" in no_error(world)
        await press(world, HISTORY)
        assert "Пополнение: +500,50 ₽" in no_error(world)
    finally:
        await world.close()


async def topup_stars_flow(backend) -> None:
    """«Пополнить» by stars: the invoice, pre_checkout and the payment credit once (4.13)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await to_topup(world, "99")
        await press(world, "Звёзды Telegram")
        payment = await latest_payment(world)
        assert (payment.kind, payment.method) == ("topup", "stars")
        [invoice] = invoices(world)
        assert invoice.title == "Пополнение баланса"
        assert invoice.prices[0].amount == payment.amount_stars
        await world.app.feed(
            world.bot, pre_checkout_update(world, payment.id, payment.amount_stars)
        )
        assert answers(world)[-1].ok
        paid = paid_update(world, payment.id, payment.amount_stars)
        await world.app.feed(world.bot, paid)
        credited = await balance_kop(world)
        assert credited >= 9_900, credited
        text = no_error(world)
        assert "Баланс пополнен на " in text, text
        # Telegram repeats the update: nothing is credited twice.
        await world.app.feed(world.bot, paid)
        assert await balance_kop(world) == credited
    finally:
        await world.close()


async def topup_below_minimum_flow(backend) -> None:
    """Below the link minimum only the methods that take the amount are offered."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        method = None
        await send(world, "/start")
        method = await merchant(world)
        await to_topup(world, "0,5")
        _, labels = screen(world)
        assert method not in labels and "⭐ Звёзды Telegram" in labels, labels
    finally:
        await world.close()


# Memory backend


async def test_balance_section(memory_screens):
    await balance_section_flow(memory_screens)


async def test_history_pages(memory_screens):
    await history_pages_flow(memory_screens)


async def test_topup_by_link(memory_screens):
    await topup_link_flow(memory_screens)


async def test_topup_by_stars(memory_screens):
    await topup_stars_flow(memory_screens)


async def test_topup_below_minimum(memory_screens):
    await topup_below_minimum_flow(memory_screens)


async def test_topup_is_not_offered_with_the_balance_off(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await fund(world, 10_000)
        await send(world, "/start")
        await press(world, BALANCE)
        assert not any("Пополнить" in label for label in screen(world)[1])
    finally:
        await world.close()


@pytest.mark.parametrize(
    ("text", "kopecks"),
    [
        ("500", 50_000),
        ("500,5", 50_050),
        ("500.05", 50_005),
        ("1 000 ₽", 100_000),
        ("1 000,00", 100_000),
        ("99 руб.", 9_900),
        ("0,01", 1),
        ("1000000", 100_000_000),
    ],
)
def test_amounts_the_bot_takes(text, kopecks):
    assert parse_rubles(text) == kopecks


@pytest.mark.parametrize(
    "text", ["", "0", "0,00", "-5", "сто", "1,234", "1e5", "1000000,01", "5 5,5,5", "NaN"]
)
def test_amounts_the_bot_asks_again(text):
    assert parse_rubles(text) is None
