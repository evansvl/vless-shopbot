"""Money properties of «Вывести» in the bot (row 3.11, spec 4.14), on the memory backend.

P1: a typed amount A, in any format the bot reads, with the balance B and the minimum M: one
request and one hold iff M <= A <= B, however often «Отправить заявку» is tapped or its update
repeated; the balance is B - A or stays B; the owner hears of each request once. The top-up
keeps its own cap on the same texts. P4: «Вывести всё» takes the balance to the kopeck.
"""

from __future__ import annotations

import asyncio

import pytest
from hypothesis import given
from hypothesis import strategies as st

from vless_shopbot_core.bot.balance import MAX_TOPUP_KOP, parse_kopecks, parse_rubles

from .fixture import Fixture, MemoryScreens
from .runner import open_world
from .test_info_promo import press, screen, send
from .test_referrals import balance, open_section, ready_to_withdraw, requested, setting

pytestmark = pytest.mark.money

balances = st.integers(min_value=1_000, max_value=10_000_000)  # 10 ₽ to 100 000 ₽
minimums = st.integers(min_value=1, max_value=50_000)
amounts = st.integers(min_value=1, max_value=1_000_000_000)  # up to 10 000 000 ₽


def _grouped(rubles: int) -> str:
    return f"{rubles:,}".replace(",", " ")


@st.composite
def typed(draw, kopecks: int) -> str:
    """`kopecks` written as a customer might: «1 500», «1500,5», «1500.50 ₽», «1500 руб.»."""
    rubles, rest = divmod(kopecks, 100)
    whole = draw(st.sampled_from([str(rubles), _grouped(rubles)]))
    if rest == 0:
        fraction = draw(st.sampled_from(["", ",00", ".00"]))
    elif rest % 10 == 0:
        fraction = draw(st.sampled_from([f",{rest // 10}", f".{rest:02d}"]))
    else:
        fraction = draw(st.sampled_from([f",{rest:02d}", f".{rest:02d}"]))
    return whole + fraction + draw(st.sampled_from(["", " ₽", "₽", " руб.", " р"]))


@given(data=st.data(), amount=amounts)
def test_typed_amounts_read_the_same_for_withdrawal_and_topup(data, amount):
    text = data.draw(typed(amount))
    assert parse_kopecks(text) == amount
    assert parse_rubles(text) == (amount if amount <= MAX_TOPUP_KOP else None)


@given(data=st.data(), held=balances, minimum=minimums, amount=amounts, taps=st.integers(1, 3))
def test_a_typed_amount_holds_once_within_the_minimum_and_the_balance(
    data, held, minimum, amount, taps
):
    held = max(held, minimum)
    text = data.draw(typed(amount))
    repeat = data.draw(st.booleans())
    asyncio.run(_withdraw_typed(held, minimum, text, amount, taps, repeat))


async def _withdraw_typed(held, minimum, text, amount, taps, repeat):
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await ready_to_withdraw(world, held)
        await setting(world, "referrals.withdrawal.methods", "card")
        await setting(world, "referrals.withdrawal.min_kop.card", minimum)
        await open_section(world)
        await press(world, "💸 Вывести")
        await send(world, text)
        allowed = minimum <= amount <= held
        if allowed:
            for _ in range(taps):
                tap = await press(world, "Отправить заявку", last_screen=False)
            if repeat:
                await world.app.feed(world.bot, tap)
        else:
            assert "Отправить заявку" not in screen(world)[1]
        assert await balance(world) == (held - amount if allowed else held)
        assert len(await requested(world)) == (1 if allowed else 0)
    finally:
        await world.close()


@given(held=balances, taps=st.integers(1, 3))
def test_withdraw_everything_takes_the_balance_to_the_kopeck(held, taps):
    asyncio.run(_withdraw_everything(held, taps))


async def _withdraw_everything(held, taps):
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await ready_to_withdraw(world, held)
        await setting(world, "referrals.withdrawal.methods", "card")
        await setting(world, "referrals.withdrawal.min_kop.card", 1)
        await open_section(world)
        await press(world, "💸 Вывести")
        await press(world, "Вывести всё")
        for _ in range(taps):
            await press(world, "Отправить заявку", last_screen=False)
        assert await balance(world) == 0
        assert len(await requested(world)) == 1
    finally:
        await world.close()
