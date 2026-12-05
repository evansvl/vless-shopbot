"""Money properties of «Вывести» in the bot (row 3.11, spec 4.14), on the memory backend.

P1: a typed amount A, in any format the bot reads, with the balance B and the minimum M: one
request and one hold iff M <= A <= B, however often «Отправить заявку» is tapped or its update
repeated; the balance is B - A or stays B; the owner hears of each request once. The top-up
keeps its own cap on the same texts. P4: «Вывести всё» takes the balance to the kopeck.
P2: «Отменить заявку» tapped 1-3 times returns exactly the hold, with one release. P3: the
customer's cancel and the owner's decision in any order move the request once; the balance is
B - A only when paid; the customer hears of a decision at most once and never of their own cancel.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from hypothesis import given
from hypothesis import strategies as st

from vless_shopbot_core.bot.balance import MAX_TOPUP_KOP, parse_kopecks, parse_rubles
from vless_shopbot_core.errors import Stale

from .fixture import Fixture, MemoryScreens
from .runner import open_world
from .test_info_promo import ports as ports_of
from .test_info_promo import press, screen, send
from .test_referrals import (
    balance,
    cancelled_told,
    decisions_told,
    open_section,
    pending_request,
    ready_to_withdraw,
    requested,
    setting,
)

pytestmark = pytest.mark.money

balances = st.integers(min_value=1_000, max_value=10_000_000)  # 10 ₽ to 100 000 ₽
minimums = st.integers(min_value=1, max_value=50_000)
amounts = st.one_of(
    st.integers(min_value=1, max_value=1_000_000_000),  # up to 10 000 000 ₽
    st.integers(min_value=10**11, max_value=10**40),  # 10 and more digits of rubles
)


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


def _releases(world, withdrawal_id: str) -> int:
    platform = world.backend.platform
    journal = platform._journal(platform.state(world.scope))
    return sum(1 for e in journal if e.kind == "release" and e.withdrawal_id == withdrawal_id)


@given(held=balances, data=st.data(), taps=st.integers(1, 3), repeat=st.booleans())
def test_cancel_taps_return_exactly_the_hold(held, data, taps, repeat):
    amount = data.draw(st.integers(min_value=1, max_value=held))
    asyncio.run(_cancel(held, amount, taps, repeat))


async def _cancel(held, amount, taps, repeat):
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await ready_to_withdraw(world, held)
        await setting(world, "referrals.withdrawal.min_kop.card", 1)
        request = await pending_request(world, amount)
        for _ in range(taps):
            tap = await press(world, "Отменить заявку", last_screen=False)
        if repeat:
            await world.app.feed(world.bot, tap)
        assert await balance(world) == held
        assert _releases(world, request.id) == 1
        assert await cancelled_told(world) == 1
    finally:
        await world.close()


@given(
    held=balances,
    data=st.data(),
    order=st.permutations(["cancel", "owner"]),
    action=st.sampled_from(["paid", "reject"]),
    taps=st.integers(1, 2),
)
def test_cancel_and_the_owner_move_the_request_once(held, data, order, action, taps):
    amount = data.draw(st.integers(min_value=1, max_value=held))
    asyncio.run(_cancel_or_decide(held, amount, order, action, taps))


async def _cancel_or_decide(held, amount, order, action, taps):
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await ready_to_withdraw(world, held)
        await setting(world, "referrals.withdrawal.min_kop.card", 1)
        request = await pending_request(world, amount)
        for step in order:
            if step == "cancel":
                for _ in range(taps):
                    await press(world, "Отменить заявку", last_screen=False)
            else:
                with contextlib.suppress(Stale):
                    await world.harness.decide_withdrawal(world.scope, request.id, action, "Пример")
        customer = world.seeded.customer_id
        final = await ports_of(world).referrals.withdrawal(world.scope, customer)
        assert final is not None and final.id == request.id
        expected = (
            "cancelled" if order[0] == "cancel" else {"paid": "paid", "reject": "rejected"}[action]
        )
        assert final.status == expected
        assert await balance(world) == (held - amount if expected == "paid" else held)
        told = await decisions_told(world)
        assert len(told) == (0 if expected == "cancelled" else 1)
        assert await cancelled_told(world) == (1 if expected == "cancelled" else 0)
    finally:
        await world.close()
