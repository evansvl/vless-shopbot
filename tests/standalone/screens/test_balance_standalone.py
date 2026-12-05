"""Row 3.10 flows of tests/core/screens/test_balance.py on standalone Postgres.

`test_concurrent_pays_and_a_topup_never_overdraw` is the Postgres half of the money properties
of tests/core/test_money_balance_bot.py: two «С баланса» and the settlement of a topup at once.

The bot handles one user's updates one at a time (`SimpleEventIsolation`), so two taps of one
user never meet in the database here: the second charge starts after the first committed.
These tests check what the losing tap shows. The database race itself (two charges, and a
topup credit before or between them, inside Postgres at once) is in
tests/standalone/test_balance_races.py.
"""

from __future__ import annotations

import asyncio

from core.screens.fixture import Fixture
from core.screens.runner import ERROR_TITLE, callback_update, open_world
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
    refunded_then_pay_order_flow,
    topup_and_pay_by_stars_flow,
    topup_and_pay_flow,
    topup_below_minimum_flow,
    topup_link_flow,
    topup_stars_flow,
)
from core.screens.test_info_promo import ports, press, send
from core.screens.test_payments import PAID, latest_payment, subscriptions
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


def _balance_rows(page) -> list:
    """Main balance rows in the order they were written (ids grow on Postgres)."""
    return sorted((e for e in page.entries if e.account == "balance"), key=lambda e: int(e.id))


def _never_negative(rows) -> None:
    running = 0
    for row in rows:
        running += row.amount_kop
        assert running >= 0, rows


async def _two_taps(world, *also) -> list[str]:
    """Two «С баланса» of two quotes at once (and `also`); the texts the bot showed then.

    The bot queues the two updates of one user, so the charges run one after another; only
    `also` (a topup check outside the bot) may overlap them in the database."""
    first, price = await _quote_button(world)
    second, again = await _quote_button(world)
    assert price == again == 9_900
    mark = len(world.session.calls)
    updates = [callback_update(world, *first), callback_update(world, *second)]
    await asyncio.gather(*(world.app.feed(world.bot, update) for update in updates), *also)
    return [t for call in world.session.calls[mark:] if (t := getattr(call, "text", None))]


async def _race_without_topup(backend) -> None:
    """15 000 on the balance, two orders of 9 900 tapped at once: one is paid, the other tap
    shows how to top up, with no error screen (spec 4.13). The bot serializes the two taps;
    `test_two_balance_payments_at_once_with_money_for_one` races the charges in Postgres."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await balance_on(world)
        await fund(world, FUNDED_KOP)
        await send(world, "/start")
        await press(world, BALANCE)  # a screen with «Главное меню»
        shown = await _two_taps(world)
        page = await ports(world).balance.history(world.scope, world.seeded.customer_id, limit=50)
        rows = _balance_rows(page)
        assert [r.amount_kop for r in rows if r.kind == "charge"] == [-9_900], rows
        assert await balance_kop(world) == FUNDED_KOP - 9_900 == 5_100
        _never_negative(rows)
        assert len(await subscriptions(world)) == 1
        assert not any(ERROR_TITLE in text for text in shown), shown
        assert sum(any(done in text for done in PAID) for text in shown) == 1, shown
        assert any("На балансе: 51,00 ₽" in text for text in shown), shown
    finally:
        await world.close()


async def _race_with_topup(backend) -> None:
    """The same with a paid topup settled at the same moment: one or two orders, never below
    zero, and a second charge only after the topup's credit.

    The order of the credit and the charges is not controlled here (in practice the credit
    lands first); `test_two_charges_and_a_topup_credit_in_both_orders` fixes both orders."""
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
        shown = await _two_taps(world, ports(world).merchant.request_check(world.scope, topup.id))
        page = await ports(world).balance.history(world.scope, world.seeded.customer_id, limit=50)
        rows = _balance_rows(page)
        charges = [r for r in rows if r.kind == "charge"]
        assert [r.amount_kop for r in charges] in ([-9_900], [-9_900, -9_900]), rows
        _never_negative(rows)
        if len(charges) == 2:
            [credit] = [r for r in rows if r.kind == "topup"]
            assert int(credit.id) < int(charges[1].id), rows
        left = await balance_kop(world)
        assert left == FUNDED_KOP + TOPUP_KOP - 9_900 * len(charges)
        assert left == sum(r.amount_kop for r in rows)
        assert len(await subscriptions(world)) == len(charges)
        assert not any(ERROR_TITLE in text for text in shown), shown
    finally:
        await world.close()


async def test_concurrent_pays_charge_once_without_a_topup(standalone_screens):
    for _ in range(3):
        await _race_without_topup(standalone_screens)


async def test_concurrent_pays_and_a_topup_never_overdraw(standalone_screens):
    """Spec 4.13: never negative, never twice, no error screen. The taps are serialized by the
    bot; the database race is in tests/standalone/test_balance_races.py."""
    for _ in range(3):
        await _race_with_topup(standalone_screens)


async def test_kept_topup_then_another_order_on_standalone(standalone_screens):
    await kept_topup_then_another_order_flow(standalone_screens)


async def test_concurrent_topup_and_pays_on_standalone(standalone_screens):
    await concurrent_topup_and_pays_flow(standalone_screens)


async def test_refunded_then_pay_order_on_standalone(standalone_screens):
    await refunded_then_pay_order_flow(standalone_screens)
