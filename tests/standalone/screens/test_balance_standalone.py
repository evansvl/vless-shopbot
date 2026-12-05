"""Row 3.10 flows of tests/core/screens/test_balance.py on standalone Postgres.

`test_concurrent_pays_and_a_topup_never_overdraw` is the Postgres half of the money properties
of tests/core/test_money_balance_bot.py: two «С баланса» and the settlement of a topup at once.
"""

from __future__ import annotations

import asyncio

from core.screens.fixture import Fixture
from core.screens.runner import callback_update, open_world
from core.screens.test_balance import (
    BALANCE,
    PAY_BALANCE,
    balance_kop,
    balance_on,
    balance_section_flow,
    balance_spent_meanwhile_flow,
    concurrent_topup_and_pays_flow,
    fund,
    history_pages_flow,
    kept_topup_then_another_order_flow,
    leftovers_with_balance_off_flow,
    pay_from_balance_flow,
    quote_total,
    topup_and_pay_by_stars_flow,
    topup_and_pay_flow,
    topup_below_minimum_flow,
    topup_link_flow,
    topup_stars_flow,
)
from core.screens.test_info_promo import ports, press, send
from core.screens.test_payments import latest_payment, subscriptions
from core.screens.test_purchase import merchant, no_error


async def test_balance_section_on_standalone(standalone_screens):
    await balance_section_flow(standalone_screens)


async def test_history_pages_on_standalone(standalone_screens):
    await history_pages_flow(standalone_screens)


async def test_topup_by_link_on_standalone(standalone_screens):
    await topup_link_flow(standalone_screens)


async def test_topup_by_stars_on_standalone(standalone_screens):
    await topup_stars_flow(standalone_screens)


async def test_topup_below_minimum_on_standalone(standalone_screens):
    await topup_below_minimum_flow(standalone_screens)


async def test_pay_from_balance_on_standalone(standalone_screens):
    await pay_from_balance_flow(standalone_screens)


async def test_topup_and_pay_on_standalone(standalone_screens):
    await topup_and_pay_flow(standalone_screens)


async def test_topup_and_pay_by_stars_on_standalone(standalone_screens):
    await topup_and_pay_by_stars_flow(standalone_screens)


async def test_balance_spent_meanwhile_on_standalone(standalone_screens):
    await balance_spent_meanwhile_flow(standalone_screens)


async def test_leftovers_with_balance_off_on_standalone(standalone_screens):
    await leftovers_with_balance_off_flow(standalone_screens)


FUNDED_KOP = 15_000
TOPUP_KOP = 10_000


async def _quote_button(world) -> tuple[tuple[str, int], int]:
    """«С баланса» of a new quote opened from the main menu, and the quote total."""
    await press(world, "Главное меню")
    for name in ("Каталог", "Стандартный", "1 месяц", "Продолжить"):
        await press(world, name)
    text = no_error(world)
    return world.session.find(PAY_BALANCE), quote_total(text)


async def _concurrent_round(backend) -> None:
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await fund(world, FUNDED_KOP)
        # A paid link topup whose settlement has not been recorded yet.
        await send(world, "/start")
        await press(world, BALANCE)
        await press(world, "Пополнить")
        await send(world, str(TOPUP_KOP // 100))
        await press(world, await merchant(world))
        topup = await latest_payment(world)
        await world.harness.provider_paid(world.scope, topup.id)
        first, price = await _quote_button(world)
        second, again = await _quote_button(world)
        assert price == again
        updates = [callback_update(world, *first), callback_update(world, *second)]
        await asyncio.gather(
            *(world.app.feed(world.bot, update) for update in updates),
            ports(world).merchant.request_check(world.scope, topup.id),
        )
        page = await ports(world).balance.history(world.scope, world.seeded.customer_id, limit=50)
        charges = [e.amount_kop for e in page.entries if e.kind == "charge"]
        left = await balance_kop(world)
        assert left >= 0
        assert charges in ([-price], [-price, -price]), charges
        assert left == FUNDED_KOP + TOPUP_KOP - price * len(charges)
        assert left == sum(e.amount_kop for e in page.entries if e.account == "balance")
        assert len(await subscriptions(world)) == len(charges)
    finally:
        await world.close()


async def test_concurrent_pays_and_a_topup_never_overdraw(standalone_screens):
    """Spec 4.13: a conditional debit under the account lock; never negative, never twice."""
    for _ in range(3):
        await _concurrent_round(standalone_screens)


async def test_kept_topup_then_another_order_on_standalone(standalone_screens):
    await kept_topup_then_another_order_flow(standalone_screens)


async def test_concurrent_topup_and_pays_on_standalone(standalone_screens):
    await concurrent_topup_and_pays_flow(standalone_screens)
