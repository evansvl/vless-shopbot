"""The standalone main balance in the engine's tables (row 2.6), beyond the port contracts."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import fakeredis
import pytest
from sqlalchemy import func, select

from shop_bot.integrations.payments.common import PaymentEvent
from shop_bot.port.models import Checkout
from shop_bot.standalone.balance import CREDITED, StandaloneBalance
from shop_bot.standalone.jobs import StandaloneJobs
from shop_bot.standalone.payments import StandalonePayments
from vless_shopbot_core.errors import TemporaryFailure
from vless_shopbot_core.models import MessageRef, Promo, TopupRequest
from vless_shopbot_core.testing.contracts._support import (
    customer,
    fact,
    key,
    new_quote,
    renew_quote,
)
from vless_shopbot_infrastructure.accounts import Accounts
from vless_shopbot_infrastructure.db import (
    Account,
    BalanceLedger,
    Database,
    Ledger,
    MergeProof,
    Order,
    PayoutDetail,
    PromoUse,
    ReferralLedger,
    WithdrawalRequest,
    now,
)
from vless_shopbot_infrastructure.db import Payment as PaymentRecord
from vless_shopbot_infrastructure.referrals import earned_total
from vless_shopbot_infrastructure.security import digest

from .harness import StandaloneHarness
from .races import race
from .test_store_contracts import ENGINE_METHODS, ProductionStoreHarness

TOPUP_KOP = 100_000
NOTICE = MessageRef(chat_id=1, message_id=1)


@pytest.fixture
async def shop(standalone_harness):
    scope = await standalone_harness.new_shop()
    await standalone_harness.store_raw_setting(scope, "balance.enabled", True)
    return standalone_harness, scope, standalone_harness.shop(scope)


async def topup(b, s, c, amount: int, *, then_pay: str | None = None, method: str = "merchant"):
    request = TopupRequest(
        request_key=key(s), amount_kop=amount, method=method, then_pay_quote_id=then_pay
    )
    return await b.balance.topup(s, c.id, request)


async def test_a_topup_is_credited_and_never_becomes_an_order(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await topup(b, s, c, TOPUP_KOP)
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    with raw.db.transaction() as session:
        order = session.get(Order, payment.id)
        assert (order.kind, order.status, order.fulfilled_at) == ("topup", CREDITED, None)
        assert session.get(Checkout, payment.id).state == "fulfilled"
        # No `v5_payments` row: a topup does not end the customer's first purchase.
        assert session.scalar(select(func.count()).where(PaymentRecord.order_id == order.id)) == 0
    # The old recovery path never applies a topup as an order.
    transport = StandalonePayments(raw.ctx).transport()
    transport.fulfill(payment.id)
    found = await b.payments.for_payer(s, payment.id, c.tg_user_id)
    assert found.status == "succeeded" and found.kind == "topup"
    assert (await b.balance.account(s, c.id)).balance_kop == TOPUP_KOP


async def test_the_old_transport_credits_a_paid_topup(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await topup(b, s, c, TOPUP_KOP)
    with raw.db.transaction() as session:
        session.get(Checkout, payment.id).state = "paid"  # recorded by a path without the hook
    transport = StandalonePayments(raw.ctx).transport()
    await asyncio.to_thread(transport.fulfill, payment.id)
    await asyncio.to_thread(transport.fulfill, payment.id)
    with raw.db.transaction() as session:
        checkout = session.get(Checkout, payment.id)
        assert (checkout.review, checkout.state) == (False, "fulfilled")
        assert session.get(Order, payment.id).status == CREDITED
    assert (await b.balance.account(s, c.id)).balance_kop == TOPUP_KOP


async def test_recovery_by_provider_polling_credits_the_topup(shop):
    h, s, raw = shop
    await h.store_raw_setting(s, "referrals.withdrawal.enabled", False)
    b = h.backends(s)
    referrer = await customer(h, s)
    c = await customer(h, s, start=f"ref_{referrer.ref_code}")
    payment = await topup(b, s, c, TOPUP_KOP)
    await b.merchant.request_invoice(s, payment.id, NOTICE)
    await h.provider_paid(s, payment.id)
    transport = StandalonePayments(raw.ctx).transport()
    await asyncio.to_thread(transport._recover_one, payment.id)  # the provider says paid
    await asyncio.to_thread(transport._recover_one, payment.id)  # the next tick fulfils it
    assert (await b.balance.account(s, c.id)).balance_kop == TOPUP_KOP
    # Referral levels come from the stored settings outside a settlement.
    assert (await b.balance.account(s, referrer.id)).bonus_balance_kop == 10_000
    found = await b.payments.for_payer(s, payment.id, c.tg_user_id)
    assert found.status == "succeeded"


async def test_a_refund_webhook_of_a_credited_topup_keeps_it_reversible(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await topup(b, s, c, TOPUP_KOP)
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    transport = StandalonePayments(raw.ctx).transport()
    with raw.db.transaction() as session:
        checkout = session.get(Checkout, payment.id)
        provider, external = checkout.provider, checkout.external_id
    event = PaymentEvent(external, payment.id, TOPUP_KOP, "RUB", "refund")
    await asyncio.to_thread(transport.apply, provider, event)
    with raw.db.transaction() as session:
        assert session.get(Order, payment.id).status == CREDITED
    found = await b.payments.for_payer(s, payment.id, c.tg_user_id)
    assert found.status == "succeeded"
    await StandaloneBalance(raw.ctx).provider_event(s, payment.id, "refund", "re_example", 30_000)
    assert (await b.balance.account(s, c.id)).balance_kop == TOPUP_KOP - 30_000


async def test_a_balance_payment_ends_a_due_top_up_and_pay(shop, monkeypatch):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    fund = await topup(b, s, c, 300_000)
    await b.payments.settle(s, fund.id, fact(fund, b.clock.now()))
    bought = await b.balance.pay(s, c.id, (await new_quote(b, s, c.id)).id, key(s))
    renewal = await renew_quote(b, s, c.id, bought.subscription_id)
    waiting = await topup(b, s, c, renewal.total_kop, then_pay=renewal.id)
    catalog = raw.ctx.port("catalog")
    original = catalog.quote

    async def crash(*args, **kwargs):
        raise RuntimeError("example: the process stopped")

    monkeypatch.setattr(catalog, "quote", crash)
    confirmed = fact(waiting, b.clock.now())
    with pytest.raises(RuntimeError):
        await b.payments.settle(s, waiting.id, confirmed)
    monkeypatch.setattr(catalog, "quote", original)
    with raw.db.transaction() as session:
        assert session.get(Order, waiting.id).then_pay_state == "due"
    await b.balance.pay(s, c.id, renewal.id, key(s))
    with raw.db.transaction() as session:
        assert session.get(Order, waiting.id).then_pay_state == "kept"
    again = await b.payments.settle(s, waiting.id, confirmed)  # a replayed webhook
    assert again.repeated
    with raw.db.transaction() as session:
        charges = session.scalar(
            select(func.count()).where(
                BalanceLedger.account_id == int(c.id), BalanceLedger.kind == "charge"
            )
        )
    assert charges == 2, "the purchase and one renewal"


async def test_referral_earnings_count_topup_accruals_and_reversals(shop):
    h, s, raw = shop
    await h.store_raw_setting(s, "referrals.withdrawal.enabled", False)
    b = h.backends(s)
    referrer = await customer(h, s)
    invited = await customer(h, s, start=f"ref_{referrer.ref_code}")
    payment = await topup(b, s, invited, TOPUP_KOP)
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    with raw.db.transaction() as session:
        assert earned_total(session, int(referrer.id)) == Decimal("100.00")
    await StandaloneBalance(raw.ctx).provider_event(s, payment.id, "refund", "re_example", 50_000)
    with raw.db.transaction() as session:
        assert earned_total(session, int(referrer.id)) == Decimal("50.00")


async def test_an_account_merge_moves_the_balances_and_their_rows(standalone_database):
    db = Database(standalone_database)
    try:
        with db.transaction() as session:
            session.add_all(
                [
                    Account(id=1001, email="test@example.test", balance_kop=500),
                    Account(id=1002, telegram_id=1002, balance_kop=300, referral_balance_kop=0),
                ]
            )
            session.flush()
            for account_id, amount in ((1001, 500), (1002, 300)):
                session.add(
                    BalanceLedger(
                        account_id=account_id,
                        kind="adjustment",
                        amount_kop=amount,
                        ref="credit_balance",
                        comment="Перенос остатка",
                    )
                )
                session.add(
                    PayoutDetail(
                        account_id=account_id,
                        method="card",
                        details_enc=b"example",
                        details_hint=f"•••• {account_id}",
                        updated_at=now() - timedelta(days=2 if account_id == 1001 else 1),
                    )
                )
            session.add(
                WithdrawalRequest(
                    id="w-example",
                    account_id=1002,
                    request_key="tg:shop:1",
                    method="card",
                    details_enc=b"example",
                    details_hint="•••• 1002",
                    amount_kop=10_000,
                    status="paid",
                )
            )
            session.add(
                MergeProof(
                    id="proof",
                    source_id=1001,
                    target_id=1002,
                    secret_hash=digest("test-secret"),
                    expires_at=now() + timedelta(minutes=5),
                )
            )
        guard = SimpleNamespace(redis=fakeredis.FakeRedis())
        Accounts(db, guard, SimpleNamespace()).confirm_telegram_link(1002, "proof.test-secret")
        with db.transaction() as session:
            (survivor,) = session.scalars(select(Account)).all()
            assert survivor.balance_kop == 800
            refs = sorted(
                session.scalars(
                    select(BalanceLedger.ref).where(BalanceLedger.account_id == survivor.id)
                )
            )
            other = 1002 if survivor.id == 1001 else 1001
            assert refs == ["credit_balance", f"merged:{other}:credit_balance"]
            (detail,) = session.scalars(select(PayoutDetail)).all()
            assert (detail.account_id, detail.details_hint) == (survivor.id, "•••• 1002")
            request = session.get(WithdrawalRequest, "w-example")
            assert request.account_id == survivor.id
            if other == 1002:
                assert request.request_key.startswith("merged:1002:")
    finally:
        db.engine.dispose()


async def test_a_paid_topup_recorded_without_the_hook_is_credited_on_check(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await topup(b, s, c, TOPUP_KOP)
    with raw.db.transaction() as session:
        checkout = session.get(Checkout, payment.id)
        checkout.state, checkout.external_id = "paid", "example-external"
    check = await b.merchant.request_check(s, payment.id)
    assert check.status == "paid" and check.settlement.kind == "topup"
    assert (await b.balance.account(s, c.id)).balance_kop == TOPUP_KOP
    again = await b.merchant.request_check(s, payment.id)
    assert again.status == "paid"
    assert (await b.balance.account(s, c.id)).balance_kop == TOPUP_KOP


async def test_a_balance_payment_uses_the_promo_code(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    await h.add_promo(s, Promo(code="EXAMPLE15", reward_type="percent", percent=15))
    await b.promos.activate(s, c.id, "EXAMPLE15")
    quote = await new_quote(b, s, c.id)
    assert any(line.kind == "promo" for line in quote.lines)
    payment = await topup(b, s, c, TOPUP_KOP)
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    settled = await b.balance.pay(s, c.id, quote.id, key(s))
    with raw.db.transaction() as session:
        assert session.get(PromoUse, settled.payment_id).state == "used"
        assert session.get(Account, int(c.id)).pending_promo is None
        order = session.get(Order, settled.payment_id)
        assert (order.pay_method, order.status) == ("balance", "paid")
    assert await b.promos.active(s, c.id) is None
    paid = await b.payments.for_payer(s, settled.payment_id, c.tg_user_id)
    assert (paid.method, paid.status, paid.amount_kop) == ("balance", "succeeded", quote.total_kop)


async def test_then_pay_left_due_by_a_temporary_failure_runs_on_the_next_settlement(
    shop, monkeypatch
):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id)
    payment = await topup(b, s, c, quote.total_kop, then_pay=quote.id)
    catalog = raw.ctx.port("catalog")
    original = catalog.quote

    async def unavailable(*args, **kwargs):
        raise TemporaryFailure("example: the database went away")

    monkeypatch.setattr(catalog, "quote", unavailable)
    confirmed = fact(payment, b.clock.now())
    with pytest.raises(TemporaryFailure):
        await b.payments.settle(s, payment.id, confirmed)
    with raw.db.transaction() as session:
        assert session.get(Order, payment.id).then_pay_state == "due"
    assert (await b.balance.account(s, c.id)).balance_kop == quote.total_kop
    monkeypatch.setattr(catalog, "quote", original)
    again = await b.payments.settle(s, payment.id, confirmed)
    assert again.repeated and again.kind == "topup"
    assert len(await b.subscriptions.list(s, c.id)) == 1
    assert (await b.balance.account(s, c.id)).balance_kop == 0
    with raw.db.transaction() as session:
        assert session.get(Order, payment.id).then_pay_state == "done"


async def test_topup_accruals_follow_the_chain_and_a_refund_reverses_them(shop):
    h, s, raw = shop
    b = h.backends(s)
    top = await customer(h, s)
    referrer = await customer(h, s, start=f"ref_{top.ref_code}")
    invited = await customer(h, s, start=f"ref_{referrer.ref_code}")
    payment = await topup(b, s, invited, TOPUP_KOP)
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))

    def referral(who) -> int:
        with raw.db.transaction() as session:
            balance = session.get(Account, int(who.id)).referral_balance_kop
            total = session.scalar(
                select(func.coalesce(func.sum(ReferralLedger.amount_kop), 0)).where(
                    ReferralLedger.account_id == int(who.id)
                )
            )
            assert balance == total
            return balance

    # The standard shop: levels 10 %, 3 %, 1 %, withdrawal on.
    assert (referral(referrer), referral(top)) == (10_000, 3_000)
    await StandaloneBalance(raw.ctx).provider_event(s, payment.id, "refund", "re_example", 50_000)
    assert (referral(referrer), referral(top)) == (5_000, 1_500)
    assert (await b.balance.account(s, invited.id)).balance_kop == TOPUP_KOP - 50_000


async def test_topup_accruals_go_to_bonuses_with_withdrawal_off(shop):
    h, s, raw = shop
    await h.store_raw_setting(s, "referrals.withdrawal.enabled", False)
    b = h.backends(s)
    referrer = await customer(h, s)
    invited = await customer(h, s, start=f"ref_{referrer.ref_code}")
    payment = await topup(b, s, invited, TOPUP_KOP)
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    assert (await b.balance.account(s, referrer.id)).bonus_balance_kop == 10_000
    with raw.db.transaction() as session:
        row = session.scalar(select(Ledger).where(Ledger.account_id == int(referrer.id)))
        assert (row.kind, row.payment_id, row.level, row.amount) == (
            "referral",
            payment.id,
            1,
            Decimal("100.000000"),
        )


async def test_a_stars_topup_refunded_by_telegram_is_reversed(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    payment = await topup(b, s, c, 50_000, method="stars")
    charge = f"stxExampleCharge{payment.id}"
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now(), charge))
    credit = (await b.balance.account(s, c.id)).balance_kop
    assert credit >= 50_000
    refunded = await b.payments.mark_refunded(s, payment.id, charge)
    assert refunded.status == "refunded"
    assert (await b.balance.account(s, c.id)).balance_kop == 0
    await b.payments.mark_refunded(s, payment.id, charge)
    with raw.db.transaction() as session:
        reversals = session.scalars(
            select(BalanceLedger.amount_kop).where(
                BalanceLedger.payment_id == payment.id, BalanceLedger.kind == "reversal"
            )
        ).all()
    assert reversals == [-credit]


async def test_history_shows_bonus_rows_of_older_versions(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    with raw.db.transaction() as session:
        session.add(Ledger(account_id=int(c.id), operation="admin:example:1", amount=Decimal(5)))
        session.add(
            Ledger(account_id=int(c.id), operation="referral_payment:example", amount=Decimal(2))
        )
    kinds = sorted(e.kind for e in (await b.balance.history(s, c.id)).entries)
    assert kinds == ["adjustment", "referral"]


class LiveHarness(ProductionStoreHarness):
    """Shops with the installation's live `Commerce` (`ApplicationPolicy`) and real payments."""

    backends = StandaloneHarness.backends


async def test_a_live_engine_takes_a_balance_payment_without_a_provider_method(
    standalone_postgres, monkeypatch
):
    from shop_bot.services import payments as service

    monkeypatch.setattr(service, "payment_methods", lambda: dict.fromkeys(ENGINE_METHODS, True))
    h = LiveHarness(standalone_postgres)
    try:
        s = await h.new_shop()
        await h.store_raw_setting(s, "balance.enabled", True)
        b = h.backends(s)
        assert h.shop(s).ctx.port("payments").engine().live
        c = await customer(h, s)
        payment = await topup(b, s, c, TOPUP_KOP)
        await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
        quote = await new_quote(b, s, c.id, method="balance")
        settled = await b.balance.pay(s, c.id, quote.id, key(s))
        assert settled.state == "applied" and settled.subscription_id is not None
        account = await b.balance.account(s, c.id)
        assert account.balance_kop == TOPUP_KOP - quote.total_kop
        with h.shop(s).db.transaction() as session:
            assert session.get(Order, settled.payment_id).environment == "live"
    finally:
        h.close()


async def no_jobs(job) -> None:
    raise AssertionError(f"no job is due here: {job}")


async def test_recovery_by_provider_polling_pays_the_then_pay_order_once(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id)
    payment = await topup(b, s, c, quote.total_kop, then_pay=quote.id)
    await b.merchant.request_invoice(s, payment.id, NOTICE)
    await h.provider_paid(s, payment.id)
    transport = StandalonePayments(raw.ctx).transport()
    await asyncio.to_thread(transport._recover_one, payment.id)
    await asyncio.to_thread(transport._recover_one, payment.id)
    with raw.db.transaction() as session:
        assert session.get(Order, payment.id).then_pay_state == "due"
    jobs = StandaloneJobs(raw.ctx)
    outcomes = await race(lambda: jobs.run_due(no_jobs), lambda: jobs.run_due(no_jobs))
    for outcome in outcomes:
        outcome.unwrap()
    await jobs.run_due(no_jobs)
    with raw.db.transaction() as session:
        assert session.get(Order, payment.id).then_pay_state == "done"
        paid = session.scalar(
            select(func.count()).where(Order.idempotency_key == f"then_pay:{payment.id}")
        )
    assert paid == 1
    assert len(await b.subscriptions.list(s, c.id)) == 1
    assert (await b.balance.account(s, c.id)).balance_kop == 0
    assert not [m for m in await h.sent(s) if m.request_key.startswith("then_pay_kept:")]


async def test_a_kept_then_pay_tells_the_customer_once(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id)
    payment = await topup(b, s, c, quote.total_kop, then_pay=quote.id)
    await h.close_sales(s)
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    jobs = StandaloneJobs(raw.ctx)
    await race(lambda: jobs.run_due(no_jobs), lambda: jobs.run_due(no_jobs))
    told = [m for m in await h.sent(s) if m.request_key == f"then_pay_kept:{payment.id}"]
    assert len(told) == 1 and "заказ не оформлен" in told[0].text
    assert told[0].to == c.id
    with raw.db.transaction() as session:
        order = session.get(Order, payment.id)
        assert (order.then_pay_state, order.then_pay["reason"]) == ("kept", "order_unavailable")
    assert (await b.balance.account(s, c.id)).balance_kop == quote.total_kop
