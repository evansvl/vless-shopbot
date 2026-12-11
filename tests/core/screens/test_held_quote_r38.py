"""Row 3.8, re-audit of 87e52e7: what was shown before a hold or a review is not paid after it.

Item 1, a quote taken before the hold:

The quote screen of a renewal, an upgrade or a downgrade carries the subscription it changes.
If that subscription is held when «Создать заказ», «С баланса» or the zero-total «Подтвердить»
is pressed, the core refuses with the hold's text before any port is asked; the port refuses
too (contracts `a_quote_taken_before_the_hold_is_not_paid` and
`a_downgrade_quoted_before_the_hold_is_not_redeemed`).

Item 2: a stars invoice sent before the payment went to review is refused at pre_checkout.
"""

from __future__ import annotations

import pytest

from vless_shopbot_core.texts import TEXTS

from .fixture import Fixture
from .runner import ERROR_TITLE, open_world
from .test_balance import PAY_BALANCE, balance_on, fund
from .test_held_r38 import HELD_TEXT, forbid, open_card, platform, set_subscription
from .test_info_promo import ports, press, screen
from .test_payments import answers, pre_checkout_update, stars_order
from .test_purchase import bought, merchant, tap

HOLDS = ["archived", "example-unknown"]


@pytest.fixture
async def world(memory_screens):
    opened = await open_world(memory_screens, Fixture())
    try:
        yield opened
    finally:
        await opened.close()


async def to_renewal_quote(world) -> None:
    await open_card(world)
    await press(world, "Продлить")
    await press(world, "1 месяц")
    if any("Продолжить" in label for label in screen(world)[1]):
        await press(world, "Продолжить")


def refused(world, state: str) -> None:
    text, labels = screen(world)
    assert ERROR_TITLE in text and HELD_TEXT[state] in text, text
    assert not any("Оплатить" in label for label in labels), labels


@pytest.mark.parametrize("state", HOLDS)
async def test_create_order_of_a_quote_taken_before_the_hold_is_refused(world, monkeypatch, state):
    await to_renewal_quote(world)
    await press(world, await merchant(world))
    assert any("Создать заказ" in label for label in screen(world)[1])
    set_subscription(world, retention=state)
    called = forbid(world, monkeypatch, "open")
    await press(world, "Создать заказ", last_screen=False)
    refused(world, state)
    assert called == []


@pytest.mark.parametrize("state", HOLDS)
async def test_pay_from_balance_of_a_quote_taken_before_the_hold_is_refused(
    world, monkeypatch, state
):
    await balance_on(world)
    await fund(world, 100_000)
    await to_renewal_quote(world)
    assert any(PAY_BALANCE in label for label in screen(world)[1]), screen(world)
    set_subscription(world, retention=state)
    called = forbid(world, monkeypatch, "pay")
    await press(world, PAY_BALANCE, last_screen=False)
    refused(world, state)
    assert called == []


@pytest.mark.parametrize("state", ["archived", "pending"])
async def test_a_downgrade_confirmed_after_the_hold_is_refused(memory_screens, monkeypatch, state):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        sid = await bought(world, "universal")
        await tap(world, f"a:downgrade:{sid}")
        await press(world, "Стандартный")
        assert any("Подтвердить" in label for label in screen(world)[1])
        shop = platform(world).state(world.scope)
        owner, sub = shop.subscriptions[sid]
        from dataclasses import replace

        shop.subscriptions[sid] = (owner, replace(sub, retention=state))
        called = forbid(world, monkeypatch, "redeem")
        await press(world, "Подтвердить", last_screen=False)
        refused(world, state)
        assert called == []
    finally:
        await world.close()


async def test_a_stars_invoice_sent_before_the_review_is_not_charged(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        payment = await stars_order(world)
        await world.harness.review_payment(world.scope, payment.id)
        await world.app.feed(
            world.bot, pre_checkout_update(world, payment.id, payment.amount_stars)
        )
        [answer] = answers(world)
        assert (answer.ok, answer.error_message) == (
            False,
            TEXTS["stars_checkout_refused"].default,
        )
        jobs = await world.harness.jobs(world.scope)
        assert not [job for job in jobs if job.kind == "stars_scan"]
        assert ports(world).clock.now() < payment.expires_at
    finally:
        await world.close()
