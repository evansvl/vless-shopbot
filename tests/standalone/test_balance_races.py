"""Races of the standalone main balance on Postgres (row 2.6, plan 7.1, 7.2).

Every racer runs in its own thread and event loop and passes a barrier first, so the
transactions overlap in Postgres (`races.race`). After each race the balance must equal the sum
of its journal, never go below zero, and every payment must be credited or charged once.
"""

from __future__ import annotations

import pytest
from helpers import signed_payment
from sqlalchemy import func, select

from shop_bot.port.models import Checkout
from shop_bot.standalone.balance import StandaloneBalance
from shop_bot.standalone.payments import StandalonePayments
from sunrise_infrastructure.db import Account, BalanceLedger, Order, PaymentRefundEvent
from vless_shopbot_core.errors import InsufficientFunds, Stale
from vless_shopbot_core.models import MessageRef, TopupRequest
from vless_shopbot_core.testing.contracts._support import customer, fact, key, new_quote

from .races import race

NOTICE = MessageRef(chat_id=1, message_id=1)
TOPUP_KOP = 100_000


@pytest.fixture
async def shop(standalone_harness):
    scope = await standalone_harness.new_shop()
    await standalone_harness.store_raw_setting(scope, "balance.enabled", True)
    return standalone_harness, scope, standalone_harness.shop(scope)


def journal(raw, customer_id: str) -> tuple[int, int]:
    """(`balance_kop`, the sum of the customer's `v5_balance_ledger` rows)."""
    with raw.db.transaction() as session:
        balance = session.get(Account, int(customer_id)).balance_kop
        total = session.scalar(
            select(func.coalesce(func.sum(BalanceLedger.amount_kop), 0)).where(
                BalanceLedger.account_id == int(customer_id)
            )
        )
    return balance, total


def rows(raw, model, **where) -> int:
    with raw.db.transaction() as session:
        query = select(func.count()).select_from(model)
        for name, value in where.items():
            query = query.where(getattr(model, name) == value)
        return session.scalar(query)


async def topup(b, s, c, amount: int, then_pay: str | None = None, method: str | None = None):
    request = TopupRequest(
        request_key=key(s),
        amount_kop=amount,
        method="merchant",
        merchant_method=method,
        then_pay_quote_id=then_pay,
    )
    return await b.balance.topup(s, c.id, request)


async def funded(h, s, amount: int):
    b = h.backends(s)
    c = await customer(h, s)
    payment = await topup(b, s, c, amount)
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    return b, c


@pytest.mark.parametrize("provider", ["cryptobot", "platega"])
async def test_two_identical_topup_webhooks_at_once_credit_once(shop, provider):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id)
    payment = await topup(b, s, c, quote.total_kop, then_pay=quote.id, method=provider)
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
    assert {item.kind for item in settled} == {"topup"}
    assert rows(raw, BalanceLedger, payment_id=payment.id, kind="topup") == 1
    assert rows(raw, Order, idempotency_key=f"then_pay:{payment.id}") == 1, "then_pay once"
    assert len(await b.subscriptions.list(s, c.id)) == 1
    assert journal(raw, c.id) == (0, 0)


async def test_balance_payment_and_topup_settlement_at_once(shop):
    h, s, raw = shop
    for _ in range(3):  # either order of the two must end consistently
        b = h.backends(s)
        c = await customer(h, s)
        first = await new_quote(b, s, c.id)
        price = first.total_kop
        waiting = await topup(b, s, c, price, then_pay=first.id)
        funding = await topup(b, s, c, price)
        await b.payments.settle(s, funding.id, fact(funding, b.clock.now()))
        second = await new_quote(b, s, c.id)
        outcomes = await race(
            lambda c=c, second=second: b.balance.pay(s, c.id, second.id, key(s)),
            lambda waiting=waiting: b.payments.settle(s, waiting.id, fact(waiting, b.clock.now())),
        )
        assert outcomes[1].unwrap().kind == "topup"
        if not outcomes[0].ok:
            # The topup's own order won the only subscription the engine keeps per account.
            assert isinstance(outcomes[0].error, Stale), outcomes[0].error
        balance, total = journal(raw, c.id)
        charges = rows(raw, BalanceLedger, account_id=int(c.id), kind="charge")
        assert balance == total == 2 * price - charges * price >= 0
        assert charges == 1 and len(await b.subscriptions.list(s, c.id)) == 1
        assert rows(raw, BalanceLedger, payment_id=waiting.id, kind="topup") == 1
        assert rows(raw, Order, idempotency_key=f"then_pay:{waiting.id}") <= 1


async def test_two_balance_payments_at_once_with_money_for_one(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    quotes = [await new_quote(b, s, c.id) for _ in range(2)]
    payment = await topup(b, s, c, quotes[0].total_kop)
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    outcomes = await race(*(lambda q=q: b.balance.pay(s, c.id, q.id, key(s)) for q in quotes))
    assert sum(outcome.ok for outcome in outcomes) == 1
    refused = [outcome.error for outcome in outcomes if not outcome.ok]
    assert isinstance(refused[0], InsufficientFunds), refused
    assert refused[0].shortfall_kop == quotes[1].total_kop
    assert journal(raw, c.id) == (0, 0)
    assert rows(raw, BalanceLedger, account_id=int(c.id), kind="charge") == 1


async def test_a_refund_webhook_twice_at_once_reverses_once(shop):
    h, s, raw = shop
    b, c = await funded(h, s, TOPUP_KOP)
    with raw.db.transaction() as session:
        payment_id = session.scalar(
            select(BalanceLedger.payment_id).where(
                BalanceLedger.account_id == int(c.id), BalanceLedger.kind == "topup"
            )
        )
    ports = StandaloneBalance(raw.ctx)
    outcomes = await race(
        *(
            lambda: ports.provider_event(s, payment_id, "refund", "re_example_race", 30_000)
            for _ in range(2)
        )
    )
    for outcome in outcomes:
        outcome.unwrap()
    assert journal(raw, c.id) == (TOPUP_KOP - 30_000, TOPUP_KOP - 30_000)
    assert rows(raw, BalanceLedger, payment_id=payment_id, kind="reversal") == 1
    assert rows(raw, PaymentRefundEvent, payment_id=payment_id) == 1
