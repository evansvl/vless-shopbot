"""Races of standalone payments on Postgres (row 2.3, plan 7.1, 7.2).

Every racer runs in its own thread and event loop and passes a barrier first, so the
transactions overlap in Postgres (`races.race`).
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from helpers import signed_payment
from sqlalchemy import func, select

from shop_bot.port.models import Checkout
from shop_bot.standalone.payments import StandalonePayments
from vless_shopbot_core.models import MessageRef, PaymentRequest
from vless_shopbot_core.testing.contracts._support import (
    buy,
    customer,
    fact,
    key,
    new_quote,
    open_payment,
    renew_quote,
)
from vless_shopbot_infrastructure.db import Order, Segment
from vless_shopbot_infrastructure.db import Payment as PaymentRecord

from .races import race

NOTICE = MessageRef(chat_id=1, message_id=1)


@pytest.fixture
async def shop(standalone_harness):
    scope = await standalone_harness.new_shop()
    return standalone_harness, scope, standalone_harness.shop(scope)


def rows(shop, model, **where) -> int:
    with shop.db.transaction() as session:
        query = select(func.count()).select_from(model)
        for name, value in where.items():
            query = query.where(getattr(model, name) == value)
        return session.scalar(query)


@pytest.mark.parametrize("provider", ["cryptobot", "platega"])
async def test_two_identical_webhooks_at_once_settle_once(shop, provider):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    _, bought = await buy(h, s, c)
    before = await b.subscriptions.get(s, c.id, bought.subscription_id)
    request = PaymentRequest(
        request_key=key(s),
        quote_id=(await renew_quote(b, s, c.id, before.id)).id,
        method="merchant",
        merchant_method=provider,
    )
    payment = await b.payments.open(s, c.id, request)
    await b.merchant.request_invoice(s, payment.id, NOTICE)
    with raw.db.transaction() as session:
        external = session.get(Checkout, payment.id).external_id
    data, body, auth = signed_payment(
        provider, payment.id, external, f"{payment.amount_kop / 100:.2f}"
    )
    headers = auth if isinstance(auth, dict) else {"crypto-pay-api-signature": auth}
    ports = StandalonePayments(raw.ctx)
    outcomes = await race(
        lambda: ports.webhook(s, provider, data, body, headers),
        lambda: ports.webhook(s, provider, data, body, headers),
    )
    settled = [outcome.unwrap() for outcome in outcomes]
    assert sorted(item.repeated for item in settled) == [False, True]
    assert {item.grant_end for item in settled} == {settled[0].grant_end}
    assert rows(raw, PaymentRecord, order_id=payment.id) == 1
    assert rows(raw, Segment, order_id=payment.id) == 1
    after = await b.subscriptions.get(s, c.id, before.id)
    assert after.expires_at == settled[0].grant_end
    assert after.expires_at - before.expires_at <= timedelta(days=30, seconds=1)
    assert after.expires_at - before.expires_at >= timedelta(days=30) - timedelta(seconds=5)


async def test_successful_payment_repeated_concurrently_extends_once(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    _, bought = await buy(h, s, c, "stars")
    before = await b.subscriptions.get(s, c.id, bought.subscription_id)
    renew = await renew_quote(b, s, c.id, before.id)
    request = type(renew.request)(
        purpose="renew",
        option_id=renew.request.option_id,
        subscription_id=before.id,
        method="stars",
    )
    quote = await b.catalog.quote(s, c.id, request)
    payment = await open_payment(b, s, c, quote, "stars")
    confirmed = fact(payment, b.clock.now(), f"stxRaceCharge{payment.id}")
    outcomes = await race(*(lambda: b.payments.settle(s, payment.id, confirmed) for _ in range(3)))
    settled = [outcome.unwrap() for outcome in outcomes]
    assert sorted(item.repeated for item in settled) == [False, True, True]
    assert all(item.state == "applied" for item in settled)
    assert rows(raw, PaymentRecord, order_id=payment.id) == 1
    assert rows(raw, Segment, order_id=payment.id) == 1
    after = await b.subscriptions.get(s, c.id, before.id)
    assert after.expires_at == settled[0].grant_end > before.expires_at


async def test_settle_racing_cancel_settles_once(shop):
    h, s, raw = shop
    b = h.backends(s)
    for _ in range(3):  # either order of the two must end the same way
        c = await customer(h, s)
        payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
        confirmed = fact(payment, b.clock.now())
        outcomes = await race(
            lambda payment=payment, confirmed=confirmed: b.payments.settle(
                s, payment.id, confirmed
            ),
            lambda payment=payment: h.cancel_payment(s, payment.id),
        )
        settlement = outcomes[0].unwrap()
        outcomes[1].unwrap()
        assert settlement.state == "applied" and not settlement.repeated
        found = await b.payments.for_payer(s, payment.id, c.tg_user_id)
        assert found.status == "succeeded"
        assert rows(raw, PaymentRecord, order_id=payment.id) == 1
        assert rows(raw, Segment, order_id=payment.id) == 1
        with raw.db.transaction() as session:
            assert session.get(Order, payment.id).fulfilled_at is not None
        assert len(await b.subscriptions.list(s, c.id)) == 1


async def test_two_opens_of_one_update_give_one_invoice(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id)
    methods = await b.merchant.methods(s)
    request = PaymentRequest(
        request_key=key(s), quote_id=quote.id, method="merchant", merchant_method=methods[0].id
    )
    outcomes = await race(
        lambda: b.payments.open(s, c.id, request), lambda: b.payments.open(s, c.id, request)
    )
    assert len({outcome.unwrap().id for outcome in outcomes}) == 1
    assert rows(raw, Order, account_id=int(c.id)) == 1
