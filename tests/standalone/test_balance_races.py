"""Races of the standalone main balance on Postgres (row 2.6, plan 7.1, 7.2).

Every racer runs in its own thread and event loop and passes a barrier first (`races.race`).
Where the database must decide, `races.Overlap` holds one racer inside its transaction until
the other is inside too or waits on a lock, so the race is real and not run one after another.
After each race the balance must equal the sum of its journal, never go below zero, and every
payment must be credited or charged once.

What keeps two charges apart on standalone: `Balance.pay` charges in `Commerce.create_order`'s
transaction, which locks the customer row and takes the global advisory locks of new operations
and of the legal documents; `charge_in` reads the balance only after them. Under those, the
debit is still conditional (`balance_kop + amount >= 0`) and `ck_v5_accounts_balance_kop`
forbids a negative balance.
"""

from __future__ import annotations

import pytest
from helpers import signed_payment
from sqlalchemy import func, select

from shop_bot.port.models import Checkout
from shop_bot.standalone import balance as balance_module
from shop_bot.standalone.balance import StandaloneBalance
from shop_bot.standalone.payments import StandalonePayments
from vless_shopbot_core.errors import InsufficientFunds, Stale
from vless_shopbot_core.models import MessageRef, TopupRequest
from vless_shopbot_core.testing.contracts._support import customer, fact, key, new_quote
from vless_shopbot_infrastructure.db import Account, BalanceLedger, Order, PaymentRefundEvent

from .races import Overlap, race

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


def never_negative(raw, customer_id: str) -> list[tuple[str, int]]:
    """The customer's journal in the order it was written; no prefix of it is below zero."""
    with raw.db.transaction() as session:
        written = session.execute(
            select(BalanceLedger.kind, BalanceLedger.amount_kop)
            .where(BalanceLedger.account_id == int(customer_id))
            .order_by(BalanceLedger.id)
        ).all()
    running = 0
    for _, amount in written:
        running += amount
        assert running >= 0, written
    return [(kind, amount) for kind, amount in written]


async def test_two_balance_payments_at_once_with_money_for_one(shop, monkeypatch):
    """Both charges are inside `create_order`'s transaction at once (or one waits on a lock):
    the database, not the bot's per-user queue, keeps the second from overdrawing."""
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    quotes = [await new_quote(b, s, c.id) for _ in range(2)]
    payment = await topup(b, s, c, quotes[0].total_kop)
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    with Overlap(raw.db.engine, {"a": ("b",), "b": ("a",)}) as overlap:
        monkeypatch.setattr(balance_module, "charge_in", overlap.before(balance_module.charge_in))
        outcomes = await race(
            *(
                overlap.racer(name, lambda q=q: b.balance.pay(s, c.id, q.id, key(s)))
                for name, q in zip("ab", quotes, strict=True)
            )
        )
    assert sum(outcome.ok for outcome in outcomes) == 1
    refused = [outcome.error for outcome in outcomes if not outcome.ok]
    assert isinstance(refused[0], InsufficientFunds), refused
    assert refused[0].shortfall_kop == quotes[1].total_kop
    assert journal(raw, c.id) == (0, 0)
    assert rows(raw, BalanceLedger, account_id=int(c.id), kind="charge") == 1
    never_negative(raw, c.id)


@pytest.mark.parametrize("credit_first", [True, False], ids=["credit_first", "credit_between"])
async def test_two_charges_and_a_topup_credit_in_both_orders(shop, monkeypatch, credit_first):
    """Money for one order, two balance payments and the credit of a second topup at once.

    The order is fixed with `Overlap`, each step overlapping the next in Postgres: the credit
    holds the customer row while both charges wait (`credit_first`), or the first charge holds
    it while the credit waits, and the credit holds it while the second charge waits
    (`credit_between`). Both orders pay both orders, and the journal never dips below zero.
    """
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    quotes = [await new_quote(b, s, c.id) for _ in range(2)]
    price = quotes[0].total_kop
    funding = await topup(b, s, c, price)
    await b.payments.settle(s, funding.id, fact(funding, b.clock.now()))
    late = await topup(b, s, c, price)

    def pay(quote):
        return lambda: b.balance.pay(s, c.id, quote.id, key(s))

    def credit():
        return b.payments.settle(s, late.id, fact(late, b.clock.now()))

    if credit_first:
        waits = {"credit": ("pay1", "pay2"), "pay1": ("pay2",), "pay2": ("pay1",)}
        starts = {"credit": None, "pay1": "credit", "pay2": "credit"}
        expected = ["topup", "topup", "charge", "charge"]
    else:
        waits = {"pay1": ("credit",), "credit": ("pay2",)}
        starts = {"pay1": None, "credit": "pay1", "pay2": "credit"}
        expected = ["topup", "charge", "topup", "charge"]
    calls = {"credit": credit, "pay1": pay(quotes[0]), "pay2": pay(quotes[1])}
    with Overlap(raw.db.engine, waits) as overlap:
        monkeypatch.setattr(balance_module, "charge_in", overlap.before(balance_module.charge_in))
        monkeypatch.setattr(
            balance_module, "credit_topup_in", overlap.after(balance_module.credit_topup_in)
        )
        outcomes = await race(
            *(overlap.racer(name, calls[name], after=starts[name]) for name in calls)
        )
    for outcome in outcomes:
        outcome.unwrap()
    written = never_negative(raw, c.id)
    assert [kind for kind, _ in written] == expected, written
    assert journal(raw, c.id) == (0, 0)
    assert len(await b.subscriptions.list(s, c.id)) == 2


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
