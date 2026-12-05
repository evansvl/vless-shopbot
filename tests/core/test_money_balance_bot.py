"""The main balance through the core bot (row 3.10, spec 4.13): properties over generated prices.

Each example plays the screens of tests/core/screens/test_balance.py on the memory backend:

- «С баланса» debits exactly the quote total once, under double taps and repeated updates;
- «Пополнить на N ₽ и оплатить» credits N (stars: what the whole stars buy) and then debits the
  total, so the balance changes only by the rounding spec 4.13 defines: the method minimum for
  a link, the whole star for stars;
- a refund of a balance payment returns its amount to the balance once, never more than paid.

tests/standalone/screens/test_balance_standalone.py checks concurrent payments on Postgres.
"""

import asyncio
import math
from decimal import Decimal

from hypothesis import example, given
from hypothesis import strategies as st

from vless_shopbot_core.testing.data import MERCHANT_MIN_KOP

from .screens.fixture import Fixture
from .screens.runner import open_world
from .screens.test_balance import (
    PAY_BALANCE,
    balance_kop,
    balance_on,
    fund,
    quote_total,
    to_order,
    topup_pay_amount,
)
from .screens.test_info_promo import ports, press, screen
from .screens.test_payments import latest_payment, paid_update, pre_checkout_update
from .screens.test_purchase import merchant, no_error
from .test_money_rubles_bot import rubles_world

prices = st.integers(min_value=1, max_value=10_000_000)  # a tariff costs at least 1 kopeck
STARS_RATE_KOP = 150  # the memory shop: 1.5 ₽ a star (`testing.data`)


async def _charges(world) -> list[int]:
    page = await ports(world).balance.history(world.scope, world.seeded.customer_id, limit=50)
    return [e.amount_kop for e in page.entries if e.account == "balance" and e.kind == "charge"]


async def pay_from_balance(price_kop: int, extra_kop: int, taps: int) -> tuple[int, int, int]:
    world = await open_world(rubles_world(price_kop), Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await fund(world, price_kop + extra_kop)
        await to_order(world)
        total = quote_total(screen(world)[0])
        pay = await press(world, PAY_BALANCE)
        for _ in range(taps):
            await press(world, PAY_BALANCE, last_screen=False)
            await world.app.feed(world.bot, pay)
        no_error(world)
        assert await _charges(world) == [-total]
        return total, await balance_kop(world), price_kop + extra_kop
    finally:
        await world.close()


@given(prices, st.integers(min_value=0, max_value=10_000_000), st.integers(0, 3))
@example(price_kop=1, extra_kop=0, taps=1)
@example(price_kop=9_900, extra_kop=0, taps=2)  # the balance is exactly the total
def test_paying_from_the_balance_debits_the_total_once(price_kop, extra_kop, taps):
    total, left, funded = asyncio.run(pay_from_balance(price_kop, extra_kop, taps))
    assert total == price_kop
    assert left == funded - total == extra_kop


async def topup_and_pay(price_kop: int, start_kop: int, stars: bool) -> dict:
    world = await open_world(rubles_world(price_kop), Fixture(subscriptions=False))
    try:
        await balance_on(world)
        if start_kop:
            await fund(world, start_kop)
        await to_order(world)
        await press(world, "Звёзды Telegram" if stars else await merchant(world))
        text, labels = screen(world)
        total, amount = quote_total(text), topup_pay_amount(labels)
        await press(world, "и оплатить")
        topup = await latest_payment(world)
        if stars:
            await world.app.feed(
                world.bot, pre_checkout_update(world, topup.id, topup.amount_stars)
            )
            paid = paid_update(world, topup.id, topup.amount_stars)
            await world.app.feed(world.bot, paid)
            await world.app.feed(world.bot, paid)
        else:
            await world.harness.provider_paid(world.scope, topup.id)
            await press(world, "Проверить оплату")
            await press(world, "Проверить оплату", last_screen=False)
        no_error(world)
        return {
            "total": total,
            "amount": amount,
            "stars": topup.amount_stars,
            "left": await balance_kop(world),
            "charges": await _charges(world),
        }
    finally:
        await world.close()


@given(prices, st.integers(min_value=0, max_value=10_000_000))
@example(price_kop=9_900, start_kop=9_899)  # one kopeck short
@example(price_kop=1, start_kop=0)
def test_topup_and_pay_by_link_changes_the_balance_only_by_the_minimum(price_kop, start_kop):
    if start_kop >= price_kop:
        start_kop = price_kop - 1
    got = asyncio.run(topup_and_pay(price_kop, start_kop, stars=False))
    shortfall = price_kop - start_kop
    assert got["total"] == price_kop
    assert got["amount"] == max(shortfall, MERCHANT_MIN_KOP)
    assert got["charges"] == [-price_kop]
    assert got["left"] == start_kop + got["amount"] - price_kop == got["amount"] - shortfall


@given(prices, st.integers(min_value=0, max_value=10_000_000))
@example(price_kop=9_900, start_kop=9_899)  # one kopeck short: one star
@example(price_kop=1, start_kop=0)
def test_topup_and_pay_by_stars_changes_the_balance_only_by_the_whole_star(price_kop, start_kop):
    if start_kop >= price_kop:
        start_kop = price_kop - 1
    got = asyncio.run(topup_and_pay(price_kop, start_kop, stars=True))
    shortfall = price_kop - start_kop
    assert got["amount"] == shortfall
    assert got["stars"] == max(1, math.ceil(Decimal(shortfall) / STARS_RATE_KOP))
    credit = got["stars"] * STARS_RATE_KOP
    assert got["charges"] == [-price_kop]
    assert got["left"] == start_kop + credit - price_kop
    assert 0 <= got["left"] < STARS_RATE_KOP


async def refund_balance_payment(price_kop: int, part_kop: int) -> tuple[int, int, int, bool]:
    world = await open_world(rubles_world(price_kop), Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await fund(world, price_kop)
        await to_order(world)
        await press(world, PAY_BALANCE)
        order = await latest_payment(world)
        before = await balance_kop(world)
        part = min(part_kop, price_kop)
        await world.harness.refund_to_balance(world.scope, order.id, part, "rf_example_1")
        await world.harness.refund_to_balance(world.scope, order.id, part, "rf_example_1")
        once = await balance_kop(world)
        refused = False
        try:
            await world.harness.refund_to_balance(
                world.scope, order.id, price_kop - part + 1, "rf_example_2"
            )
        except Exception:
            refused = True
        return before, once, part, refused and await balance_kop(world) == once
    finally:
        await world.close()


@given(prices, st.integers(min_value=1, max_value=10_000_000))
@example(price_kop=1, part_kop=1)
def test_a_refund_of_a_balance_payment_returns_to_the_balance_once(price_kop, part_kop):
    before, once, part, over_refused = asyncio.run(refund_balance_payment(price_kop, part_kop))
    assert before == 0
    assert once == part
    assert over_refused
