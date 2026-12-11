"""Races of standalone referrals and withdrawals on Postgres (row 2.6, plan 7.1, 7.2).

Every racer runs in its own thread and event loop and passes a barrier first (`races.race`).
After each race every journal must add up to its balance and each payment must accrue or
reverse once per level.
"""

from __future__ import annotations

import pytest
from helpers import signed_payment
from sqlalchemy import func, select

from shop_bot.port.models import Checkout
from shop_bot.standalone.payments import StandalonePayments
from shop_bot.standalone.referrals import StandaloneReferrals
from vless_shopbot_core.errors import Conflict, Stale
from vless_shopbot_core.models import MessageRef, PaymentFact, PaymentRequest
from vless_shopbot_core.testing.contracts._support import (
    buy,
    customer,
    key,
    new_quote,
    withdraw,
)
from vless_shopbot_infrastructure.db import Account, Ledger, PaymentRefundEvent, ReferralLedger

from .races import race

NOTICE = MessageRef(chat_id=1, message_id=1)
CARD = "4111 1111 1111 1111"


@pytest.fixture
async def shop(standalone_harness):
    scope = await standalone_harness.new_shop()
    return standalone_harness, scope, standalone_harness.shop(scope)


def referral(raw, customer_id: str) -> int:
    """`referral_balance_kop`, checked against the sum of the customer's journal."""
    with raw.db.transaction() as session:
        balance = session.get(Account, int(customer_id)).referral_balance_kop
        total = session.scalar(
            select(func.coalesce(func.sum(ReferralLedger.amount_kop), 0)).where(
                ReferralLedger.account_id == int(customer_id)
            )
        )
    assert balance == total
    return balance


def rows(raw, model, **where) -> int:
    with raw.db.transaction() as session:
        query = select(func.count()).select_from(model)
        for name, value in where.items():
            query = query.where(getattr(model, name) == value)
        return session.scalar(query)


async def chain(h, s, size: int):
    people = [await customer(h, s)]
    while len(people) < size:
        people.append(await customer(h, s, start=f"ref_{people[-1].ref_code}"))
    return people


async def ready(h, s, credit: int):
    b = h.backends(s)
    c = await customer(h, s)
    await b.referrals.save_payout_details(s, c.id, "card", CARD)
    await h.credit_referral(s, c.id, credit)
    return b, c


async def test_paid_and_cancel_of_one_request_at_once_move_it_once(shop):
    h, s, raw = shop
    for _ in range(3):
        b, c = await ready(h, s, 50_000)
        request = await withdraw(b.referrals, s, c.id, "card", 20_000, key(s))
        outcomes = await race(
            lambda request=request: h.decide_withdrawal(s, request.id, "paid"),
            lambda c=c, request=request: b.referrals.cancel_withdrawal(s, c.id, request.id, key(s)),
        )
        failed = [outcome.error for outcome in outcomes if not outcome.ok]
        assert len(failed) == 1 and isinstance(failed[0], Stale), failed
        shown = await b.referrals.withdrawal(s, c.id)
        assert referral(raw, c.id) == (30_000 if shown.status == "paid" else 50_000)
        assert rows(raw, ReferralLedger, withdrawal_id=request.id, kind="release") == (
            0 if shown.status == "paid" else 1
        )


async def test_two_requests_at_once_hold_once(shop):
    h, s, raw = shop
    b, c = await ready(h, s, 50_000)
    outcomes = await race(
        *(lambda: withdraw(b.referrals, s, c.id, "card", 20_000, key(s)) for _ in range(2))
    )
    assert sum(outcome.ok for outcome in outcomes) == 1
    assert all(isinstance(o.error, Conflict) for o in outcomes if not o.ok), outcomes
    assert referral(raw, c.id) == 30_000
    assert rows(raw, ReferralLedger, account_id=int(c.id), kind="hold") == 1


async def test_two_sends_of_one_confirm_screen_at_once_make_one_request(shop):
    """A double tap of «Отправить заявку» (row 3.11): one key and one shown account."""
    h, s, raw = shop
    b, c = await ready(h, s, 50_000)
    [shown] = await b.referrals.payout_details(s, c.id)
    send = key(s)
    outcomes = await race(
        *(
            lambda: b.referrals.request_withdrawal(s, c.id, "card", 20_000, shown.updated_at, send)
            for _ in range(2)
        )
    )
    assert all(outcome.ok for outcome in outcomes), outcomes
    assert len({outcome.value.id for outcome in outcomes}) == 1
    assert referral(raw, c.id) == 30_000
    assert rows(raw, ReferralLedger, account_id=int(c.id), kind="hold") == 1
    owner = [m for m in await h.sent(s) if m.to == "owner" and m.text == "withdrawal_requested"]
    assert len(owner) == 1


async def test_a_refund_event_twice_at_once_reverses_each_level_once(shop):
    h, s, raw = shop
    top, referrer, payer = await chain(h, s, 3)
    payment, _ = await buy(h, s, payer)
    accrued = (referral(raw, referrer.id), referral(raw, top.id))
    assert all(accrued)
    ports = StandalonePayments(raw.ctx)
    part = (payment.amount_kop or 0) // 2
    outcomes = await race(
        *(
            lambda: ports.provider_event(s, payment.id, "refund", "re_example_race", part)
            for _ in range(2)
        )
    )
    for outcome in outcomes:
        outcome.unwrap()
    assert rows(raw, PaymentRefundEvent, payment_id=payment.id) == 1
    assert rows(raw, ReferralLedger, payment_id=payment.id, kind="reversal") == 2
    amount = payment.amount_kop or 0
    assert (referral(raw, referrer.id), referral(raw, top.id)) == tuple(
        reward - reward * part // amount for reward in accrued
    )


@pytest.mark.parametrize("provider", ["cryptobot", "platega"])
async def test_a_settlement_and_a_webhook_of_one_payment_at_once_accrue_once(shop, provider):
    h, s, raw = shop
    await h.store_raw_setting(s, "referrals.withdrawal.enabled", False)
    b = h.backends(s)
    top, referrer, payer = await chain(h, s, 3)
    request = PaymentRequest(
        request_key=key(s),
        quote_id=(await new_quote(b, s, payer.id)).id,
        method="merchant",
        merchant_method=provider,
    )
    payment = await b.payments.open(s, payer.id, request)
    await b.merchant.request_invoice(s, payment.id, NOTICE)
    with raw.db.transaction() as session:
        external = session.get(Checkout, payment.id).external_id
    data, body, auth = signed_payment(
        provider, payment.id, external, f"{payment.amount_kop / 100:.2f}"
    )
    headers = auth if isinstance(auth, dict) else {"crypto-pay-api-signature": auth}
    ports = StandalonePayments(raw.ctx)
    confirmed = PaymentFact(
        source="merchant",
        paid_at=b.clock.now(),
        amount_kop=payment.amount_kop,
        provider_payment_id=external,
    )
    outcomes = await race(
        lambda: ports.webhook(s, provider, data, body, headers),
        lambda: b.payments.settle(s, payment.id, confirmed),
    )
    for outcome in outcomes:
        outcome.unwrap()
    with raw.db.transaction() as session:
        accruals = session.scalars(
            select(Ledger.level).where(Ledger.payment_id == payment.id, Ledger.kind == "referral")
        ).all()
        legacy = session.scalar(
            select(func.count()).where(Ledger.operation.like("referral_payment:%"))
        )
    assert sorted(accruals) == [1, 2], "one accrual per level of the chain"
    assert legacy == 0, "the one-level reward of older versions is not written"
    info = await StandaloneReferrals(raw.ctx).info(s, referrer.id)
    assert info.levels[0].earned_kop > 0 and info.payout == "bonus"
