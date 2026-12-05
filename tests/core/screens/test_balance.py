"""Row 3.10 on the core app: the main balance section, its history, topups and paying from it.

Spec 4.13 and 8.3 «баланс». The `*_flow` functions take any `ScreenBackend`;
tests/standalone/screens/test_balance_standalone.py runs them on Postgres.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import timedelta

import pytest

from vless_shopbot_core.bot.balance import parse_rubles
from vless_shopbot_core.money.referrals import JournalEntry
from vless_shopbot_core.texts import TEXTS, render

from .fixture import TARIFFS, Fixture
from .runner import World, callback_update, open_world
from .test_info_promo import memory_backend, ports, press, screen, send
from .test_payments import (
    PAID,
    answers,
    invoices,
    latest_payment,
    paid_update,
    pre_checkout_update,
    subscriptions,
)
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


_TOTAL = re.compile(r"Итого: (?:</b>)?([\d\u00a0 ]+),(\d\d) ₽")
_TOPUP_PAY = re.compile(r"Пополнить на ([\d\u00a0 ]+),(\d\d) ₽ и оплатить")
PAY_BALANCE = "👛 С баланса"


def _kopecks(found: re.Match | None, text: str) -> int:
    assert found is not None, text
    return int(re.sub(r"\D", "", found.group(1))) * 100 + int(found.group(2))


def quote_total(text: str) -> int:
    return _kopecks(_TOTAL.search(text), text)


def topup_pay_amount(labels: list[str]) -> int:
    text = "\n".join(labels)
    return _kopecks(_TOPUP_PAY.search(text), text)


async def to_order(world: World) -> None:
    """From /start to the step after «Продолжить» of a new standard subscription for a month."""
    await send(world, "/start")
    for name in ("Каталог", "Стандартный", "1 месяц", "Продолжить"):
        await press(world, name)
    no_error(world)


async def pay_from_balance_flow(backend) -> None:
    """Enough on the balance: no methods, «С баланса» debits the quote total once (4.13)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await fund(world, 20_000)
        await to_order(world)
        text, labels = screen(world)
        assert "Способ оплаты: С баланса" in text and "На балансе: 200,00 ₽" in text, text
        assert PAY_BALANCE in labels and not any("Создать заказ" in b for b in labels), labels
        total = quote_total(text)
        pay = await press(world, PAY_BALANCE)
        assert any(done in no_error(world) for done in PAID)
        payment = await latest_payment(world)
        assert (payment.method, payment.status, payment.amount_kop) == (
            "balance",
            "succeeded",
            total,
        )
        [sub] = await subscriptions(world)
        assert await balance_kop(world) == 20_000 - total
        # A second tap and the same update again: nothing is charged twice.
        await press(world, PAY_BALANCE, last_screen=False)
        await world.app.feed(world.bot, pay)
        assert await balance_kop(world) == 20_000 - total
        assert await subscriptions(world) == [sub]
        await send(world, "/start")
        await press(world, BALANCE)
        await press(world, HISTORY)
        assert f"Оплата заказа: -{total // 100},{total % 100:02d} ₽" in no_error(world)
    finally:
        await world.close()


async def topup_and_pay_flow(backend) -> None:
    """Short of money: the topup method, «Пополнить на N ₽ и оплатить», then the order is
    paid from the balance once the topup is (spec 4.13)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await fund(world, 1_000)
        await to_order(world)
        text, labels = screen(world)
        assert "На балансе: 10,00 ₽" in text, text
        method = await merchant(world)
        assert method in labels and "⭐ Звёзды Telegram" in labels, labels
        await press(world, method)
        text, labels = screen(world)
        total = quote_total(text)
        amount = topup_pay_amount(labels)
        assert amount >= total - 1_000, (amount, total)
        assert not any(PAY_BALANCE == b or "Создать заказ" in b for b in labels), labels
        create = await press(world, "и оплатить")
        topup = await latest_payment(world)
        assert (topup.kind, topup.method, topup.status) == ("topup", "merchant", "pending")
        assert topup.amount_kop == amount and topup.then_pay_quote_id is not None
        await press(world, "и оплатить", last_screen=False)
        await world.app.feed(world.bot, create)
        assert (await latest_payment(world)).id == topup.id
        await world.harness.provider_paid(world.scope, topup.id)
        await press(world, "Проверить оплату")
        text = no_error(world)
        assert "Баланс пополнен на " in text and any(done in text for done in PAID), text
        [sub] = await subscriptions(world)
        assert await balance_kop(world) == 1_000 + amount - total
        await press(world, "Проверить оплату", last_screen=False)
        assert await balance_kop(world) == 1_000 + amount - total
        assert await subscriptions(world) == [sub]
    finally:
        await world.close()


def text_of(world: World, message_id: int) -> str:
    """The text the message shows now: its last send or edit."""
    for call, shown in zip(reversed(world.session.calls), reversed(world.session.message_ids)):
        if shown == message_id and getattr(call, "text", None) is not None:
            return call.text
    raise AssertionError(f"message {message_id} was not shown")


async def _topup_and_pay_order(world: World):
    """A pending «Пополнить на N ₽ и оплатить» by link; its topup and its «Проверить оплату»."""
    await press(world, await merchant(world))
    await press(world, "и оплатить")
    return await latest_payment(world), world.session.find("Проверить оплату")


async def kept_topup_then_another_order_flow(backend) -> None:
    """The order of a kept topup is not paid: its order message must not say «Оплата получена»
    after another order is paid from the same money (spec 4.13, review B1)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await to_order(world)
        topup, check = await _topup_and_pay_order(world)
        await world.harness.cancel_payment(world.scope, topup.id)
        await world.harness.provider_paid(world.scope, topup.id)
        await world.app.feed(world.bot, callback_update(world, *check))
        text = text_of(world, check[1])
        assert "Баланс пополнен на " in text and not any(d in text for d in PAID), text
        assert await subscriptions(world) == []
        await to_order(world)
        await press(world, PAY_BALANCE)
        assert any(done in no_error(world) for done in PAID)
        [sub] = await subscriptions(world)
        await world.app.feed(world.bot, callback_update(world, *check))
        text = text_of(world, check[1])
        assert "Баланс пополнен на " in text and not any(d in text for d in PAID), text
    finally:
        await world.close()


async def refunded_then_pay_order_flow(backend) -> None:
    """The order of «Пополнить и оплатить» refunded to the balance: «Проверить оплату» on its
    topup no longer says «Оплата получена» (review of e6e8448, spec 4.13)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await to_order(world)
        topup, check = await _topup_and_pay_order(world)
        await world.harness.provider_paid(world.scope, topup.id)
        await world.app.feed(world.bot, callback_update(world, *check))
        assert any(done in text_of(world, check[1]) for done in PAID)
        customer_id = world.seeded.customer_id
        order = await ports(world).balance.then_paid(world.scope, customer_id, topup.id)
        assert order is not None and order.amount_kop is not None
        await world.harness.refund_to_balance(
            world.scope, order.id, order.amount_kop, "rf_example_1"
        )
        await world.app.feed(world.bot, callback_update(world, *check))
        text = text_of(world, check[1])
        assert "Баланс пополнен на " in text and not any(d in text for d in PAID), text
    finally:
        await world.close()


async def concurrent_topup_and_pays_flow(backend) -> None:
    """Two «Пополнить и оплатить»: the second cancels the first; both checked at once, each
    message shows its own outcome (spec 4.13, review B1)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await to_order(world)
        first, first_check = await _topup_and_pay_order(world)
        await world.harness.advance(timedelta(seconds=1))  # the newest topup is the second
        await to_order(world)  # a new message: «Проверить оплату» is a stable button
        second, second_check = await _topup_and_pay_order(world)
        assert first.id != second.id and first_check[1] != second_check[1]
        for topup in (first, second):
            await world.harness.provider_paid(world.scope, topup.id)
        await asyncio.gather(
            *(
                world.app.feed(world.bot, callback_update(world, *check))
                for check in (first_check, second_check)
            )
        )
        kept, paid = text_of(world, first_check[1]), text_of(world, second_check[1])
        assert "Баланс пополнен на " in kept and not any(d in kept for d in PAID), kept
        assert "Баланс пополнен на " in paid and any(d in paid for d in PAID), paid
        assert len(await subscriptions(world)) == 1
    finally:
        await world.close()


async def topup_and_pay_by_stars_flow(backend) -> None:
    """«Пополнить на N ₽ и оплатить» in stars: the invoice, then the order (spec 4.13)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await to_order(world)
        await press(world, "Звёзды Telegram")
        text, labels = screen(world)
        total = quote_total(text)
        assert topup_pay_amount(labels) == total
        await press(world, "и оплатить")
        topup = await latest_payment(world)
        assert (topup.kind, topup.method) == ("topup", "stars")
        [invoice] = invoices(world)
        assert invoice.title == "Пополнение баланса"
        await world.app.feed(world.bot, pre_checkout_update(world, topup.id, topup.amount_stars))
        assert answers(world)[-1].ok
        paid = paid_update(world, topup.id, topup.amount_stars)
        await world.app.feed(world.bot, paid)
        assert any(done in no_error(world) for done in PAID)
        [sub] = await subscriptions(world)
        left = await balance_kop(world)
        await world.app.feed(world.bot, paid)
        assert await balance_kop(world) == left >= 0
        assert await subscriptions(world) == [sub]
    finally:
        await world.close()


async def balance_spent_meanwhile_flow(backend) -> None:
    """«С баланса» after the money went elsewhere: nothing is charged, the topup step shows."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await fund(world, 20_000)
        await to_order(world)
        await world.harness.adjust_balance(
            world.scope, world.seeded.customer_id, -15_000, "Тест", "adj_example_2"
        )
        await press(world, PAY_BALANCE)
        text, labels = screen(world)
        assert "На балансе: 50,00 ₽" in no_error(world), text
        assert await merchant(world) in labels, labels
        assert await balance_kop(world) == 5_000 and await subscriptions(world) == []
    finally:
        await world.close()


async def leftovers_with_balance_off_flow(backend) -> None:
    """Balance off: money left pays an order it covers, otherwise a separate invoice (4.13)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await fund(world, 1_000)
        await to_order(world)
        _, labels = screen(world)
        assert await merchant(world) in labels and PAY_BALANCE not in labels, labels
        await press(world, await merchant(world))
        assert any("Создать заказ" in b for b in screen(world)[1])
        await fund(world, 20_000, "adj_example_2")
        await to_order(world)
        text, labels = screen(world)
        assert PAY_BALANCE in labels, labels
        total = quote_total(text)
        await press(world, PAY_BALANCE)
        assert any(done in no_error(world) for done in PAID)
        assert await balance_kop(world) == 21_000 - total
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


async def test_pay_from_balance(memory_screens):
    await pay_from_balance_flow(memory_screens)


async def test_topup_and_pay(memory_screens):
    await topup_and_pay_flow(memory_screens)


async def test_kept_topup_then_another_order(memory_screens):
    await kept_topup_then_another_order_flow(memory_screens)


async def test_refunded_then_pay_order(memory_screens):
    await refunded_then_pay_order_flow(memory_screens)


async def test_concurrent_topup_and_pays(memory_screens):
    await concurrent_topup_and_pays_flow(memory_screens)


async def test_topup_and_pay_by_stars(memory_screens):
    await topup_and_pay_by_stars_flow(memory_screens)


async def test_balance_spent_meanwhile(memory_screens):
    await balance_spent_meanwhile_flow(memory_screens)


async def test_leftovers_with_balance_off(memory_screens):
    await leftovers_with_balance_off_flow(memory_screens)


async def test_bonuses_and_balance_pay_together(memory_screens):
    """Bonuses go into the quote; the balance pays the rest in the same step (4.5, 4.13)."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await fund(world, 20_000)
        platform = world.backend.platform
        bonus = JournalEntry(
            journal="bonus",
            kind="referral",
            customer_id=world.seeded.customer_id,
            amount_kop=3_000,
            level=1,
            payment_id="example-payment",
        )
        platform._write_journal(platform.state(world.scope), [bonus])
        bonus_before = (
            await ports(world).balance.account(world.scope, world.seeded.customer_id)
        ).bonus_balance_kop
        assert bonus_before > 0
        await to_order(world)
        await press(world, "Использовать допустимые бонусы")
        text, _ = screen(world)
        total = quote_total(text)
        await press(world, PAY_BALANCE)
        assert any(done in no_error(world) for done in PAID)
        account = await ports(world).balance.account(world.scope, world.seeded.customer_id)
        assert account.balance_kop == 20_000 - total
        assert account.bonus_balance_kop < bonus_before
        assert total + (bonus_before - account.bonus_balance_kop) == 9_900
    finally:
        await world.close()


def _stars_only_shop():
    standard, universal = TARIFFS
    options = tuple(replace(o, price_kop=None) for o in standard.options)
    return memory_backend(tariffs=(replace(standard, options=options), universal))


async def test_a_stars_only_tariff_offers_no_failing_button_with_the_balance_on():
    """Review B3: spec 4.13 «только с баланса» has no rule for a tariff priced only in stars
    (owner question); meanwhile the bot offers no method that would always be refused."""
    world = await open_world(_stars_only_shop(), Fixture(subscriptions=False))
    try:
        await to_order(world)
        assert "⭐ Звёзды Telegram" in screen(world)[1], "balance off: stars as before"
        await balance_on(world)
        await fund(world, 1_000_000)
        await to_order(world)
        text, labels = screen(world)
        assert TEXTS["payment_stars_only"].default in no_error(world), text
        assert TEXTS["payment_method_body"].default not in text, text
        assert not any("Звёзды" in b or "С баланса" in b for b in labels), labels
        assert any(TEXTS["button_support_write"].default in b for b in labels), labels
    finally:
        await world.close()


async def test_a_stale_stars_button_of_a_stars_only_tariff_leads_to_no_dead_end():
    """Review of 40e7e3a: «Звёзды Telegram» from before the balance was turned on gives the
    same screen as the method step, not a quote whose order is always refused."""
    world = await open_world(_stars_only_shop(), Fixture(subscriptions=False))
    try:
        await to_order(world)
        data, message_id = world.session.find("Звёзды Telegram")
        await balance_on(world)
        await world.app.feed(world.bot, callback_update(world, data, message_id))
        text, labels = screen(world)
        assert TEXTS["payment_stars_only"].default in no_error(world), text
        assert not any("Создать заказ" in b for b in labels), labels
    finally:
        await world.close()


async def test_a_stale_link_button_with_the_balance_on_pays_from_the_balance(memory_screens):
    """Review of 40e7e3a: a method button from before the balance was turned on goes back to
    the method step, which pays from the balance (spec 4.13), not to «Создать заказ»."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await to_order(world)
        data, message_id = world.session.find(await merchant(world))
        await balance_on(world)
        await fund(world, 20_000)
        await world.app.feed(world.bot, callback_update(world, data, message_id))
        text, labels = screen(world)
        assert "Способ оплаты: С баланса" in no_error(world), text
        assert PAY_BALANCE in labels and not any("Создать заказ" in b for b in labels), labels
        change = TEXTS["button_change_method"].default
        assert not any(change in b for b in labels), "as the balance flow: no method to change"
    finally:
        await world.close()


async def test_a_stale_link_button_short_of_money_goes_back_in_one_tap(memory_screens):
    """Re-audit of 2847665: the top-up step reached by a stale method button has one step of
    methods in its trail, so «Назад» leaves it with one tap."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await to_order(world)
        before = screen(world)[0]
        data, message_id = world.session.find(await merchant(world))
        await press(world, "Назад")
        periods = screen(world)[0]
        await balance_on(world)
        await world.app.feed(world.bot, callback_update(world, data, message_id))
        topup_step = no_error(world)
        assert "и оплатить" not in topup_step and topup_step != before
        await press(world, "Назад")
        assert screen(world)[0] == periods
    finally:
        await world.close()


async def test_an_option_without_any_price_is_not_called_stars_only():
    """Re-audit of 2847665: `payment_stars_only` only for a tariff with a price in stars."""
    standard, universal = TARIFFS
    options = tuple(replace(o, price_kop=None, price_stars=None) for o in standard.options)
    shop = memory_backend(tariffs=(replace(standard, options=options), universal))
    world = await open_world(shop, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await to_order(world)
        text = no_error(world)
        assert TEXTS["payment_stars_only"].default not in text, text
    finally:
        await world.close()


async def test_stars_above_one_invoice_are_not_offered(memory_screens):
    """Review B5: one Telegram invoice takes at most 100 000 stars (150 000 ₽ at 1.5 ₽)."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await to_topup(world, "150000")
        assert "⭐ Звёзды Telegram" in screen(world)[1]
        await to_topup(world, "150000,01")
        _, labels = screen(world)
        assert "⭐ Звёзды Telegram" not in labels and await merchant(world) in labels, labels
    finally:
        await world.close()


async def test_stars_above_one_invoice_are_not_offered_for_top_up_and_pay():
    standard, universal = TARIFFS
    options = tuple(replace(o, price_kop=20_000_000 * o.months) for o in standard.options)
    world = await open_world(
        memory_backend(tariffs=(replace(standard, options=options), universal)),
        Fixture(subscriptions=False),
    )
    try:
        await balance_on(world)
        await to_order(world)
        _, labels = screen(world)
        assert "⭐ Звёзды Telegram" not in labels and await merchant(world) in labels, labels
    finally:
        await world.close()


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


async def test_a_failure_after_a_recorded_stars_topup_says_it_is_recorded(
    memory_screens, monkeypatch
):
    """Review B5: «top up and pay» fails after the stars topup is credited; the owner alert
    must say the payment is recorded, not that it is lost (spec 4.5, 4.13)."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await to_order(world)
        await press(world, "Звёзды Telegram")
        await press(world, "и оплатить")
        topup = await latest_payment(world)
        await world.app.feed(world.bot, pre_checkout_update(world, topup.id, topup.amount_stars))
        b = ports(world)
        real_settle = type(b.payments).settle
        events = []
        real_to_owner = type(b.outbox).to_owner

        async def settle_then_fail(self, s, payment_id, fact):
            await real_settle(self, s, payment_id, fact)
            raise RuntimeError("example: the order after the topup failed")

        async def to_owner(self, s, event, request_key):
            events.append(event)
            return await real_to_owner(self, s, event, request_key)

        monkeypatch.setattr(type(b.payments), "settle", settle_then_fail)
        monkeypatch.setattr(type(b.outbox), "to_owner", to_owner)
        await world.app.feed(world.bot, paid_update(world, topup.id, topup.amount_stars))
        assert (await latest_payment(world)).status == "succeeded"
        [event] = events
        what = dict(event.details)["Что случилось"]
        assert "уже записан" in what and "не записана" not in what, what
    finally:
        await world.close()


async def test_a_failure_before_the_record_still_says_not_recorded(memory_screens, monkeypatch):
    """Review of 2ef917c: a charge the port did not record keeps «не записана»."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await to_order(world)
        await press(world, "Звёзды Telegram")
        await press(world, "Создать заказ")
        payment = await latest_payment(world)
        b = ports(world)
        events = []
        real_to_owner = type(b.outbox).to_owner

        async def settle_fails(self, s, payment_id, fact):
            raise RuntimeError("example: nothing was written")

        async def to_owner(self, s, event, request_key):
            events.append(event)
            return await real_to_owner(self, s, event, request_key)

        monkeypatch.setattr(type(b.payments), "settle", settle_fails)
        monkeypatch.setattr(type(b.outbox), "to_owner", to_owner)
        await world.app.feed(world.bot, paid_update(world, payment.id, payment.amount_stars))
        assert (await latest_payment(world)).status == "pending"
        [event] = events
        assert "не записана" in dict(event.details)["Что случилось"]
    finally:
        await world.close()


def _shop_with_monthly_price(price_kop: int):
    """The memory shop where «Стандартный» costs `price_kop` a month."""
    standard, universal = TARIFFS
    options = tuple(replace(o, price_kop=price_kop * o.months) for o in standard.options)
    return memory_backend(tariffs=(replace(standard, options=options), universal))


@pytest.mark.parametrize(
    "price_kop, offered",
    [(100_000 * 150, True), (100_000 * 150 + 1, False)],
    ids=["exactly_one_invoice", "one_star_over"],
)
async def test_top_up_and_pay_offers_stars_up_to_one_invoice(price_kop, offered):
    """Review of 035fed4: a shortfall of exactly 100 000 stars (1.5 ₽ a star) fits one Telegram
    invoice; one kopeck more needs a 100 001st star, so stars are not offered."""
    world = await open_world(_shop_with_monthly_price(price_kop), Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await to_order(world)
        _, labels = screen(world)
        assert ("⭐ Звёзды Telegram" in labels) is offered, labels
        assert await merchant(world) in labels, labels
    finally:
        await world.close()


async def stars_only(world: World) -> None:
    """Merchant methods off: stars are the only way to pay."""
    await world.harness.store_raw_setting(world.scope, "payments.methods", {"card": False})


async def test_the_topup_prompt_names_the_stars_maximum_and_why_a_sum_is_refused(memory_screens):
    """Review of 035fed4: with stars only, a sum above one invoice of stars is asked again
    with the reason, not with the bare prompt; the prompt names the maximum (1.5 ₽ a star)."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await stars_only(world)
        maximum = render("topup_stars_max", {"amount": "150 000,00 ₽"})
        await to_topup(world, "150000,01")
        text, labels = screen(world)
        assert TEXTS["topup_stars_over"].default in text, text
        assert "Введите сумму пополнения. Минимум: 1 ⭐." in text and maximum in text, text
        assert not any("Звёзды" in label for label in labels), labels
        await send(world, "150000")
        assert "⭐ Звёзды Telegram" in screen(world)[1]
    finally:
        await world.close()


async def test_the_topup_prompt_has_no_stars_maximum_without_stars(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await world.harness.store_raw_setting(world.scope, "payments.stars_enabled", False)
        await send(world, "/start")
        await press(world, BALANCE)
        await press(world, "Пополнить")
        assert "Звёздами" not in no_error(world)
    finally:
        await world.close()


async def test_top_up_and_pay_by_stars_only_above_one_invoice_says_why():
    """Review of 035fed4: not «Способы оплаты временно недоступны», which is not temporary."""
    world = await open_world(
        _shop_with_monthly_price(100_000 * 150 + 1), Fixture(subscriptions=False)
    )
    try:
        await balance_on(world)
        await stars_only(world)
        await to_order(world)
        text, labels = screen(world)
        limit = render("payment_stars_limit", {"limit": "100 000 ⭐", "stars": "100 001 ⭐"})
        assert limit in text and TEXTS["payment_methods_other_none"].default in text, text
        assert TEXTS["payment_methods_none"].default not in text, text
        assert not any("Звёзды" in label for label in labels), labels
    finally:
        await world.close()
