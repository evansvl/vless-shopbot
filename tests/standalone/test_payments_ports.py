"""Standalone `Payments` and `MerchantGateway` beyond the shared contracts (row 2.3).

The shops are the standard shop of the harness: store, settings and payment hooks seed it, the
provider HTTP side is `hooks.payments.FakeProviders`. Nothing here reaches a real network.
"""

from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta

import pytest
from helpers import signed_payment
from sqlalchemy import func, select

from shop_bot.integrations.payments import telegram_stars
from shop_bot.integrations.payments.config import build
from shop_bot.port.models import Checkout
from shop_bot.standalone.payments import StandalonePayments, provider_keys
from shop_bot.standalone.store.common import on_the_shop_clock
from vless_shopbot_core.errors import Conflict, Forbidden, InvalidInput, NotFound
from vless_shopbot_core.jobs import run_job
from vless_shopbot_core.models import JobRequest, MessageRef, PaymentFact, PaymentRequest
from vless_shopbot_core.testing.contracts._support import (
    buy,
    customer,
    fact,
    key,
    new_quote,
    open_payment,
)
from vless_shopbot_infrastructure.db import Order, Segment
from vless_shopbot_infrastructure.db import Payment as PaymentRecord

from .harness import ManualClock, StandaloneHarness
from .hooks import payments as hooks

NOTICE = MessageRef(chat_id=1, message_id=1)


@pytest.fixture
async def shop(standalone_harness):
    scope = await standalone_harness.new_shop()
    return standalone_harness, scope, standalone_harness.shop(scope)


async def by_link(b, s, c, quote, provider: str):
    """A link payment of this provider (a merchant method id is a provider)."""
    request = PaymentRequest(
        request_key=key(s), quote_id=quote.id, method="merchant", merchant_method=provider
    )
    return await b.payments.open(s, c.id, request)


def count(shop, model, **where) -> int:
    with shop.db.transaction() as session:
        query = select(func.count()).select_from(model)
        for name, value in where.items():
            query = query.where(getattr(model, name) == value)
        return session.scalar(query)


def checkout(shop, payment_id: str) -> Checkout:
    with shop.db.transaction() as session:
        return session.get(Checkout, payment_id)


async def test_keys_are_the_installations_and_never_the_global_settings(shop, monkeypatch):
    h, s, raw = shop

    def global_read(*args, **kwargs):
        raise AssertionError("the standalone ports read the process-wide settings")

    monkeypatch.setattr("shop_bot.integrations.payments.config.get_all_settings", global_read)
    b = h.backends(s)
    methods = await b.merchant.methods(s)
    assert [(m.id, m.title) for m in methods] == [
        ("platega", "Platega"),
        ("cryptobot", "CryptoBot"),
    ]
    c = await customer(h, s)
    payment = await by_link(b, s, c, await new_quote(b, s, c.id), "cryptobot")
    state = await b.merchant.request_invoice(s, payment.id, NOTICE)
    assert state.status == "ready" and state.url == f"{hooks.PAY_URL}/1"
    call = raw.providers.calls[-1]
    assert call.host == "pay.crypt.bot" and call.body["payload"] == payment.id
    raw.ctx.env = {"CRYPTOBOT_TOKEN": "env-token"}  # the environment wins over stored keys
    keys = await raw.ctx.run(provider_keys, raw.ctx)
    assert keys["cryptobot_token"] == "env-token" and keys["platega_secret"] == hooks.SECRET


async def test_link_invoice_is_created_once_and_repeats(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id))
    assert checkout(raw, payment.id).state == "prepared" and not raw.providers.calls
    first = await b.merchant.request_invoice(s, payment.id, NOTICE)
    again = await b.merchant.request_invoice(s, payment.id, NOTICE)
    assert first.status == again.status == "ready" and again.url == first.url
    assert len(raw.providers.calls) == 1
    found = await b.payments.for_payer(s, payment.id, c.tg_user_id)
    assert found is not None and found.confirmation_url == first.url
    with pytest.raises(NotFound):
        await b.merchant.request_invoice(s, "missing", NOTICE)


async def test_failed_provider_gives_a_failed_invoice_and_checking(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id))
    hooks.providers(raw).fail = True
    state = await b.merchant.request_invoice(s, payment.id, NOTICE)
    assert state.status in ("preparing", "failed")
    assert (await b.payments.for_payer(s, payment.id, c.tg_user_id)).status != "succeeded"


async def test_stars_invoice_is_never_sent_by_create_or_recover(shop, monkeypatch):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id, method="stars")
    payment = await open_payment(b, s, c, quote, "stars")
    saved = checkout(raw, payment.id)
    assert saved.state == "pending" and saved.provider_amount == quote.total_stars
    assert saved.provider_currency == "XTR" and payment.expires_at is not None

    async def sent(*args, **kwargs):
        raise AssertionError("a stars invoice was sent by the payments transport")

    monkeypatch.setattr(telegram_stars, "create_invoice", sent)
    with raw.db.transaction() as session:  # even a checkout left in `prepared`
        session.get(Checkout, payment.id).state = "prepared"
    ports = StandalonePayments(raw.ctx)
    await raw.ctx.run(ports.transport().create, payment.id)
    assert checkout(raw, payment.id).state == "pending"
    with pytest.raises(Conflict):
        await b.merchant.request_invoice(s, payment.id, NOTICE)


async def test_check_reports_paid_and_records_once(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await by_link(b, s, c, await new_quote(b, s, c.id), "platega")
    await b.merchant.request_invoice(s, payment.id, NOTICE)
    assert (await b.merchant.request_check(s, payment.id)).status == "unpaid"
    await h.provider_paid(s, payment.id)
    paid = await b.merchant.request_check(s, payment.id)
    assert paid.status == "paid" and not paid.settlement.repeated
    assert paid.settlement.state == "applied" and paid.settlement.subscription_id
    again = await b.merchant.request_check(s, payment.id)
    assert again.settlement.repeated and again.settlement.grant_end == paid.settlement.grant_end
    assert count(raw, PaymentRecord) == 1 and count(raw, Segment, order_id=payment.id) == 1
    settled = await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    assert settled.repeated


async def test_settle_refuses_facts_that_do_not_match(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id))
    wrong = PaymentFact(
        source="merchant",
        paid_at=b.clock.now(),
        amount_kop=(payment.amount_kop or 0) - 1,
        provider_payment_id="example-provider",
    )
    with pytest.raises(Conflict):
        await b.payments.settle(s, payment.id, wrong)
    stars = PaymentFact(source="stars", paid_at=b.clock.now(), amount_stars=1, tg_charge_id="x")
    with pytest.raises(Conflict):
        await b.payments.settle(s, payment.id, stars)
    incomplete = PaymentFact(source="merchant", paid_at=b.clock.now())
    with pytest.raises(InvalidInput):
        await b.payments.settle(s, payment.id, incomplete)
    assert count(raw, PaymentRecord) == 0
    assert (await b.payments.for_payer(s, payment.id, c.tg_user_id)).status == "pending"


@pytest.mark.parametrize("provider", ["cryptobot", "platega"])
async def test_signed_webhook_settles_and_a_forged_one_is_refused(shop, provider):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await by_link(b, s, c, await new_quote(b, s, c.id), provider)
    await b.merchant.request_invoice(s, payment.id, NOTICE)
    external = checkout(raw, payment.id).external_id
    amount = f"{payment.amount_kop / 100:.2f}"
    ports = StandalonePayments(raw.ctx)

    def headers(auth):
        return auth if isinstance(auth, dict) else {"crypto-pay-api-signature": auth}

    data, body, auth = signed_payment(provider, payment.id, external, amount)
    forged = body.replace(amount.encode(), b"1.00")
    with pytest.raises(Forbidden):
        await ports.webhook(s, provider, data | {"amount": "1.00"}, forged, headers(auth))
    settled = await ports.webhook(s, provider, data, body, headers(auth))
    assert settled is not None and not settled.repeated and settled.state == "applied"
    again = await ports.webhook(s, provider, data, body, headers(auth))
    assert again.repeated and again.subscription_id == settled.subscription_id
    assert count(raw, PaymentRecord) == 1


async def test_cancelled_invoice_still_settles(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    await h.cancel_payment(s, payment.id)
    assert (await b.payments.for_payer(s, payment.id, c.tg_user_id)).status == "cancelled"
    settled = await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    assert not settled.repeated and settled.state == "applied"
    assert (await b.payments.for_payer(s, payment.id, c.tg_user_id)).status == "succeeded"


async def test_stars_refund_is_recorded_once_and_keeps_the_term(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment, settled = await buy(h, s, c, "stars")
    charge = f"stxExampleCharge{payment.id}"
    with pytest.raises(NotFound):
        await b.payments.mark_refunded(s, payment.id, "stxOther")
    refunded = await b.payments.mark_refunded(s, payment.id, charge)
    again = await b.payments.mark_refunded(s, payment.id, charge)
    assert refunded.status == again.status == "refunded"
    sub = await b.subscriptions.get(s, c.id, settled.subscription_id)
    assert sub is not None and sub.expires_at == settled.grant_end


async def test_orders_of_the_ports_keep_terms_and_quote_inputs(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id)
    payment = await open_payment(b, s, c, quote)
    docs = await b.legal.current(s)
    assert payment.terms.conditions_hash == docs.terms.conditions_hash
    assert payment.amount_kop == quote.total_kop and payment.kind == "purchase"
    with raw.db.transaction() as session:
        order = session.get(Order, payment.id)
        assert order.source == "bot" and order.quote_id == quote.id
    context = build(telegram_stars.Config, hooks.KEYS).context()
    stars = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    assert checkout(raw, stars.id).context == context


@pytest.mark.parametrize("method", ["merchant", "stars"])
async def test_payments_follow_the_shop_clock(standalone_postgres, method):
    """The engine order of `Payments.open` is checked on the shop's clock, as quotes are made.

    On the system clock a quote made two days back on the shop's clock was already stale.
    """
    h = StandaloneHarness(standalone_postgres, ManualClock(datetime.now(UTC) - timedelta(days=2)))
    try:
        s = await h.new_shop()
        b = h.backends(s)
        c = await customer(h, s)
        quote = await new_quote(b, s, c.id, method=method)
        payment = await open_payment(b, s, c, quote, method)
        assert payment.status == "pending" and payment.quote_id == quote.id
        settled = await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
        assert settled.state == "applied" and settled.subscription_id is not None
    finally:
        h.close()


ENGINE_PATHS = (
    "vless_shopbot_infrastructure.billing",
    "vless_shopbot_infrastructure.commerce",
    "vless_shopbot_infrastructure.provisioning",
    "vless_shopbot_infrastructure.refund_reviews",
    "shop_bot.port.commerce",
    "shop_bot.port.payments",
)


@pytest.mark.parametrize("name", ENGINE_PATHS)
def test_engine_modules_on_payment_paths_follow_the_shop_clock(name):
    """Refunds (`Billing.refund`), fulfilment and provider events stamp the shop's time."""
    shop_time = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
    module = importlib.import_module(name)
    assert on_the_shop_clock(lambda: shop_time, lambda: module.now())() == shop_time


async def test_a_kept_stars_payment_is_recorded_by_the_due_job(shop):
    """Row 3.5 review M1: the job keeps the fact; `run_job` records it once the port takes it."""
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    paid = PaymentFact(
        source="stars",
        paid_at=b.clock.now(),
        amount_stars=payment.amount_stars,
        tg_charge_id="stxExampleKept",
    )
    job = JobRequest(
        kind="stars_scan",
        payment_id=payment.id,
        run_at=b.clock.now(),
        fact=paid,
        payer=c.tg_user_id,
    )
    await b.jobs.schedule(s, job)
    port = raw.ctx.port("jobs")
    assert await port.run_due(lambda due: run_job(b, s, due)) == 1
    found = await b.payments.for_payer(s, payment.id, c.tg_user_id)
    assert found.status == "succeeded"
    assert await port.run_due(lambda due: run_job(b, s, due)) == 0


async def test_a_refused_kept_fact_stays_for_a_retry(shop):
    h, s, raw = shop
    b = h.backends(s)
    paid = PaymentFact(
        source="stars", paid_at=b.clock.now(), amount_stars=50, tg_charge_id="stxExampleLost"
    )
    job = JobRequest(kind="stars_scan", payment_id="missing", run_at=b.clock.now(), fact=paid)
    await b.jobs.schedule(s, job)
    port = raw.ctx.port("jobs")
    assert await port.run_due(lambda due: run_job(b, s, due)) == 0
    assert await h.jobs(s) == [job], "the job is scheduled again, not dropped"


async def test_a_stars_order_above_one_invoice_creates_nothing(shop):
    """Telegram takes at most 100 000 stars in one invoice: `open` refuses before an order or
    a checkout exists, so no pending order waits for an invoice that never comes."""
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    await h.store_raw_setting(s, "payments.stars_rate", "0.01")
    quote = await new_quote(b, s, c.id, method="stars", extra_devices=97)
    assert quote.total_stars is not None and quote.total_stars > 100_000
    orders, checkouts = count(raw, Order), count(raw, Checkout)
    with pytest.raises(Conflict) as caught:
        await open_payment(b, s, c, quote, "stars")
    assert caught.value.code == "stars_invoice_limit"
    assert (count(raw, Order), count(raw, Checkout)) == (orders, checkouts)
