"""Money review of row 2.3: second charges, failures after a recorded fact, invoice reuse with
bonuses and promo codes, stalled links, reserves of cancelled invoices, refused facts on a fresh
invoice, secrets in errors, concurrent opens of one quote."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from shop_bot.port.models import Checkout
from shop_bot.port.payments import Payments as Transport
from shop_bot.standalone.jobs import open_records_in
from shop_bot.standalone.payments import _event
from vless_shopbot_core.errors import Conflict
from vless_shopbot_core.models import MessageRef, PaymentFact, PaymentRequest, Promo
from vless_shopbot_core.testing.contracts._support import (
    customer,
    fact,
    key,
    new_quote,
    open_payment,
)
from vless_shopbot_infrastructure.db import Account, Audit, Order, PromoUse, Segment, Setting
from vless_shopbot_infrastructure.db import Payment as PaymentRecord

from .hooks import payments as hooks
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


def account(shop, customer_id: str) -> Account:
    with shop.db.transaction() as session:
        return session.get(Account, int(customer_id))


def give_bonuses(shop, customer_id: str, rubles: str) -> None:
    with shop.db.transaction() as session:
        session.get(Account, int(customer_id)).bonus_balance = Decimal(rubles)


async def test_a_second_stars_charge_is_recorded_for_the_owner_never_as_a_repeat(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    first = await b.payments.settle(s, payment.id, fact(payment, b.clock.now(), "stxFirst"))
    second = await b.payments.settle(s, payment.id, fact(payment, b.clock.now(), "stxSecond"))
    assert first.state == "applied" and not first.repeated
    assert second.state == "pending" and not second.repeated and second.grant_end is None
    again = await b.payments.settle(s, payment.id, fact(payment, b.clock.now(), "stxSecond"))
    assert again.repeated and again.state == "pending"
    assert rows(raw, PaymentRecord, order_id=payment.id) == 2
    assert rows(raw, Segment, order_id=payment.id) == 1, "the term is extended once"
    assert rows(raw, Audit, action="duplicate_stars_charge") == 1
    with raw.db.transaction() as session:
        queued = [r for r in open_records_in(session) if r.kind == "payment_event"]
    assert len(queued) == 1 and ("Списание", "stxSecond") in queued[0].details
    refunded = await b.payments.mark_refunded(s, payment.id, "stxSecond")
    assert refunded.status == "succeeded", "the first charge still pays the invoice"
    assert (await b.payments.mark_refunded(s, payment.id, "stxFirst")).status == "refunded"


async def test_concurrent_different_charges_are_both_recorded(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    outcomes = await race(
        lambda: b.payments.settle(s, payment.id, fact(payment, b.clock.now(), "stxOne")),
        lambda: b.payments.settle(s, payment.id, fact(payment, b.clock.now(), "stxTwo")),
    )
    settled = [o.unwrap() for o in outcomes]
    assert not any(item.repeated for item in settled)
    assert sorted(item.state for item in settled) == ["applied", "pending"]
    assert rows(raw, PaymentRecord, order_id=payment.id) == 2
    assert rows(raw, Segment, order_id=payment.id) == 1


async def test_a_database_error_after_the_recorded_fact_answers_pending(shop, monkeypatch):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    original, calls = Transport.fulfill, []

    def flaky(self, identifier):
        calls.append(identifier)
        if len(calls) == 1:
            raise OperationalError("select 1", {}, Exception("connection lost"))
        return original(self, identifier)

    monkeypatch.setattr(Transport, "fulfill", flaky)
    confirmed = fact(payment, b.clock.now())
    first = await b.payments.settle(s, payment.id, confirmed)
    assert first.state == "pending" and not first.repeated
    retry = await b.payments.settle(s, payment.id, confirmed)
    assert retry.state == "applied" and retry.repeated
    assert rows(raw, Segment, order_id=payment.id) == 1


async def test_reuse_counts_the_invoices_own_bonus_reserve(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    give_bonuses(raw, c.id, "30")
    first = await open_payment(b, s, c, await new_quote(b, s, c.id, use_bonus=True))
    assert account(raw, c.id).bonus_reserved == Decimal("30")
    second = await open_payment(b, s, c, await new_quote(b, s, c.id, use_bonus=True))
    assert second.id == first.id and second.amount_kop == first.amount_kop
    assert rows(raw, Order, account_id=int(c.id)) == 1
    assert account(raw, c.id).bonus_reserved == Decimal("30")


async def test_reuse_with_a_promo_code_and_not_after_the_keys_change(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    await h.add_promo(s, Promo(code="EXAMPLE10", reward_type="percent", percent=10))
    await b.promos.activate(s, c.id, "EXAMPLE10")
    first = await open_payment(b, s, c, await new_quote(b, s, c.id))
    second = await open_payment(b, s, c, await new_quote(b, s, c.id))
    assert second.id == first.id
    raw.ctx.env = {"PLATEGA_SECRET": "another-secret"}  # the merchant keys changed
    other = await open_payment(b, s, c, await new_quote(b, s, c.id))
    assert other.id != first.id


async def test_a_link_that_never_came_is_failed_and_not_given_again(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    give_bonuses(raw, c.id, "30")
    first = await open_payment(b, s, c, await new_quote(b, s, c.id, use_bonus=True))
    hooks.providers(raw).fail = True
    state = await b.merchant.request_invoice(s, first.id, NOTICE)
    assert state.status == "failed"
    assert account(raw, c.id).bonus_reserved == 0, "the failed invoice gave its bonuses back"
    assert (await b.payments.for_payer(s, first.id, c.tg_user_id)).status == "failed"
    hooks.providers(raw).fail = False
    second = await open_payment(b, s, c, await new_quote(b, s, c.id, use_bonus=True))
    assert second.id != first.id
    assert (await b.merchant.request_invoice(s, second.id, NOTICE)).status == "ready"


async def test_cancel_gives_the_reserve_back_and_a_late_payment_takes_it_again(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    give_bonuses(raw, c.id, "30")
    await h.add_promo(s, Promo(code="EXAMPLE10", reward_type="percent", percent=10))
    await b.promos.activate(s, c.id, "EXAMPLE10")
    payment = await open_payment(
        b, s, c, await new_quote(b, s, c.id, method="stars", use_bonus=True), "stars"
    )
    assert account(raw, c.id).bonus_reserved == Decimal("30")
    await h.cancel_payment(s, payment.id)
    await h.cancel_payment(s, payment.id)  # once
    assert account(raw, c.id).bonus_reserved == 0
    with raw.db.transaction() as session:
        assert session.get(PromoUse, payment.id).state == "released"
    settled = await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    assert settled.state == "applied" and not settled.repeated
    after = account(raw, c.id)
    assert after.bonus_reserved == 0 and after.bonus_balance == 0, "spend_late took them again"
    with raw.db.transaction() as session:
        assert session.get(PromoUse, payment.id).state == "used"


async def test_a_refused_fact_leaves_a_fresh_invoice_as_it_was(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id))
    wrong = PaymentFact(
        source="merchant",
        paid_at=b.clock.now(),
        amount_kop=(payment.amount_kop or 0) + 1,
        provider_payment_id="example-provider",
    )
    with pytest.raises(Conflict):
        await b.payments.settle(s, payment.id, wrong)
    with raw.db.transaction() as session:
        assert session.get(Checkout, payment.id).state == "prepared"
    assert (await b.merchant.request_invoice(s, payment.id, NOTICE)).status == "ready"


async def test_provider_key_errors_never_carry_the_keys(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id))
    secret = "SECRET-not-a-uuid-31337"
    with raw.db.transaction() as session:
        session.get(Setting, "site:platega_merchant_id").value = {"value": secret}
    for call in (
        lambda: b.merchant.request_invoice(s, payment.id, NOTICE),
        lambda: b.payments.settle(s, payment.id, fact(payment, b.clock.now())),
    ):
        with pytest.raises(Conflict) as caught:
            await call()
        error = caught.value
        assert error.code == "provider_keys_invalid"
        assert error.__cause__ is None and error.__suppress_context__
        assert secret not in str(error) and secret not in repr(error)
    ports = hooks.ports(raw)
    with pytest.raises(Exception) as caught:
        await ports.webhook(s, "platega", {}, b"{}", {"X-Secret": "x"})
    assert caught.value.__cause__ is None and secret not in repr(caught.value)


async def test_two_opens_of_one_quote_with_different_keys_give_one_invoice(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id)
    methods = await b.merchant.methods(s)

    def request():
        return PaymentRequest(
            request_key=key(s), quote_id=quote.id, method="merchant", merchant_method=methods[0].id
        )

    first, second = request(), request()
    outcomes = await race(
        lambda: b.payments.open(s, c.id, first), lambda: b.payments.open(s, c.id, second)
    )
    assert len({outcome.unwrap().id for outcome in outcomes}) == 1
    assert rows(raw, Order, account_id=int(c.id)) == 1


async def test_a_late_payment_through_the_old_path_takes_the_released_reserve_again(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    give_bonuses(raw, c.id, "30")
    payment = await open_payment(
        b, s, c, await new_quote(b, s, c.id, method="stars", use_bonus=True), "stars"
    )
    await h.cancel_payment(s, payment.id)
    assert account(raw, c.id).bonus_reserved == 0
    transport = hooks.ports(raw).transport()
    with raw.db.transaction() as session:  # what the old routes and recovery do
        order, checkout = session.get(Order, payment.id), session.get(Checkout, payment.id)
        event = _event(
            order, checkout, session.get(Account, int(c.id)), fact(payment, b.clock.now())
        )
    await raw.ctx.run(transport.apply, "telegram_stars", event)
    await raw.ctx.run(transport.fulfill, payment.id)
    with raw.db.transaction() as session:
        assert session.get(Order, payment.id).fulfilled_at is not None
    after = account(raw, c.id)
    assert (after.bonus_balance, after.bonus_reserved) == (0, 0), "no bonuses appear from nothing"


async def test_a_second_charge_before_the_first_is_fulfilled_waits_outside_the_order(
    shop, monkeypatch
):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    original, calls = Transport.fulfill, []

    def flaky(self, identifier):
        calls.append(identifier)
        if len(calls) <= 2:
            raise OperationalError("select 1", {}, Exception("connection lost"))
        return original(self, identifier)

    monkeypatch.setattr(Transport, "fulfill", flaky)
    first = await b.payments.settle(s, payment.id, fact(payment, b.clock.now(), "stxA"))
    second = await b.payments.settle(s, payment.id, fact(payment, b.clock.now(), "stxB"))
    assert first.state == second.state == "pending" and not second.repeated
    assert rows(raw, PaymentRecord, order_id=payment.id) == 0
    retry = await b.payments.settle(s, payment.id, fact(payment, b.clock.now(), "stxA"))
    assert retry.state == "applied"
    with raw.db.transaction() as session:
        order = session.get(Order, payment.id)
        assert order.status == "paid" and order.fulfilled_at is not None
    assert rows(raw, PaymentRecord, order_id=payment.id) == 1
    assert rows(raw, Segment, order_id=payment.id) == 1
    assert (await b.payments.settle(s, payment.id, fact(payment, b.clock.now(), "stxB"))).repeated
    kept = await b.payments.mark_refunded(s, payment.id, "stxB")
    assert kept.status == "succeeded"
    assert rows(raw, Audit, action="payment_refunded") == 1


async def test_the_first_charge_of_an_old_bot_invoice_is_not_a_second_charge(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    with raw.db.transaction() as session:  # as the old bot's `create` leaves the checkout
        session.get(Checkout, payment.id).external_id = "stars-invoice-1-2"
    settled = await b.payments.settle(s, payment.id, fact(payment, b.clock.now(), "stxReal"))
    assert settled.state == "applied" and not settled.repeated
    assert rows(raw, Audit, action="duplicate_stars_charge") == 0


async def test_a_stalled_link_and_a_cancel_release_the_reserve_once(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    give_bonuses(raw, c.id, "30")
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, use_bonus=True))
    hooks.providers(raw).fail = True
    assert (await b.merchant.request_invoice(s, payment.id, NOTICE)).status == "failed"
    assert (await b.merchant.request_invoice(s, payment.id, NOTICE)).status == "failed"
    await h.cancel_payment(s, payment.id)
    await h.cancel_payment(s, payment.id)
    assert account(raw, c.id).bonus_reserved == 0
    assert account(raw, c.id).bonus_balance == Decimal("30")


async def test_an_installation_without_documents_still_sells(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s, accept=False)
    with raw.db.transaction() as session:  # the owner never configured documents
        session.delete(session.get(Setting, "legal"))
    assert await b.legal.current(s) is None
    for method in ("merchant", "stars"):
        payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method=method), method)
        assert payment.terms.id == "none" and payment.terms.conditions_hash == ""
    settled = await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    assert settled.state == "applied" and settled.subscription_id is not None
