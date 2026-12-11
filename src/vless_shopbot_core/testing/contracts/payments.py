"""Contracts of Payments and MerchantGateway."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from ...errors import (
    Conflict,
    DomainError,
    NotFound,
    SalesClosed,
    Stale,
    TemporaryFailure,
    TermsRequired,
)
from ...models import MessageRef, PaymentRequest, QuoteRequest
from ._support import (
    buy,
    capability,
    contract,
    customer,
    fact,
    key,
    new_quote,
    open_payment,
    raises,
    renew_quote,
)
from .harness import Harness
from .subscriptions import REFUSED

NOTICE = MessageRef(chat_id=500_000_001, message_id=42)

# Payments


@contract("Payments")
async def a_stars_invoice_is_claimed_once(h: Harness) -> None:
    """One invoice per payment (spec 4.5); a release lets the next claim send it again."""
    s, other = await h.new_shop(), await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    results = await asyncio.gather(
        *(b.payments.claim_stars_invoice(s, payment.id) for _ in range(3))
    )
    assert sorted(results) == [False, False, True], results
    await b.payments.release_stars_invoice(s, payment.id)
    assert await b.payments.claim_stars_invoice(s, payment.id) is True
    assert await b.payments.claim_stars_invoice(s, payment.id) is False
    with raises(NotFound):
        await b.payments.claim_stars_invoice(s, "missing")
    with raises(NotFound):
        await h.backends(other).payments.claim_stars_invoice(other, payment.id)


@contract("Payments")
async def a_stale_invoice_claim_is_taken_again_a_sent_one_never(h: Harness) -> None:
    """A crash between the claim and `sendInvoice` leaves a claim: after a minute it is taken
    again, so the order gets its invoice; once `stars_invoice_sent` marks it, never (spec 4.5)."""
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    assert await b.payments.claim_stars_invoice(s, payment.id) is True
    await h.advance(timedelta(seconds=59))
    assert await b.payments.claim_stars_invoice(s, payment.id) is False
    await h.advance(timedelta(seconds=2))
    assert await b.payments.claim_stars_invoice(s, payment.id) is True, "the claim is stale"
    await b.payments.stars_invoice_sent(s, payment.id)
    await h.advance(timedelta(minutes=10))
    assert await b.payments.claim_stars_invoice(s, payment.id) is False


@contract("Payments")
async def open_repeats_by_request_key(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id, method="stars")
    request = PaymentRequest(request_key=key(s), quote_id=quote.id, method="stars")
    first = await b.payments.open(s, c.id, request)
    again = await b.payments.open(s, c.id, request)
    assert again.id == first.id
    # Past the 15-minute reuse window only the request_key can give the same payment back.
    await h.advance(timedelta(minutes=16))
    try:
        late = await b.payments.open(s, c.id, request)
    except DomainError as error:
        raise AssertionError(f"a repeated request_key was checked again: {error!r}") from error
    assert late.id == first.id
    assert first.status == "pending" and first.kind == "purchase" and first.method == "stars"
    assert first.amount_stars == quote.total_stars and first.payer_tg_user_id == c.tg_user_id
    docs = await b.legal.current(s)
    assert docs is not None and first.terms.conditions_hash == docs.terms.conditions_hash


@contract("Payments")
async def open_with_a_foreign_quote_is_not_found(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    b = h.backends(s)
    owner, intruder = await customer(h, s), await customer(h, s)
    quote = await new_quote(b, s, owner.id)
    with raises(NotFound):
        await open_payment(b, s, intruder, quote)
    twin = await customer(h, other, owner.tg_user_id)
    with raises(NotFound):
        await open_payment(h.backends(other), other, twin, quote)
    payment = await open_payment(b, s, owner, quote)
    assert payment.quote_id == quote.id


@contract("Payments")
async def open_needs_terms_a_fresh_quote_and_open_sales(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    stranger = await customer(h, s, accept=False)
    with raises(TermsRequired):
        await open_payment(b, s, stranger, await new_quote(b, s, stranger.id))
    c = await customer(h, s)
    old = await new_quote(b, s, c.id)
    await h.advance(timedelta(days=1))
    with raises(Stale):
        await open_payment(b, s, c, old)
    fresh = await new_quote(b, s, c.id)
    await h.close_sales(s)
    with raises(SalesClosed):
        await open_payment(b, s, c, fresh)


@contract("Payments")
async def pending_invoice_is_reused_for_15_minutes(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    first = await open_payment(b, s, c, await new_quote(b, s, c.id))
    await h.advance(timedelta(minutes=10))
    again = await open_payment(b, s, c, await new_quote(b, s, c.id))
    assert again.id == first.id, "the same order within 15 minutes reuses the invoice"
    stars = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    assert stars.id != first.id, "another method is another invoice"
    await h.advance(timedelta(minutes=6))
    later = await open_payment(b, s, c, await new_quote(b, s, c.id))
    assert later.id != first.id and later.status == "pending"


@contract("Payments")
async def orders_are_paid_from_the_balance_when_it_is_on(h: Harness) -> None:
    s = await h.new_shop()
    await h.store_raw_setting(s, "balance.enabled", True)
    b = h.backends(s)
    c = await customer(h, s)
    for method in ("merchant", "stars"):
        with raises(Conflict) as caught:
            await open_payment(b, s, c, await new_quote(b, s, c.id, method=method), method)
        assert getattr(caught.value, "code", None) == "balance_only"
    assert await b.subscriptions.list(s, c.id) == []


@contract("Payments")
async def for_payer_finds_only_the_payers_payment(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    assert c.tg_user_id is not None
    found = await b.payments.for_payer(s, payment.id, c.tg_user_id)
    assert found is not None and found.id == payment.id
    assert await b.payments.for_payer(s, payment.id, c.tg_user_id + 1) is None
    assert await b.payments.for_payer(s, "missing", c.tg_user_id) is None
    assert await h.backends(other).payments.for_payer(other, payment.id, c.tg_user_id) is None


@contract("Payments")
async def a_paid_order_sent_to_review_reads_back_on_review(h: Harness) -> None:
    """`Payment.review` (row 3.8): a paid order the backend sends to review reads back paid and
    on review, with no link to pay; one never sent there reads back without review. The core
    then offers nothing to pay and says «нужна проверка» (review of 578503e)."""
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    assert c.tg_user_id is not None
    payment, _ = await buy(h, s, c)
    before = await b.payments.for_payer(s, payment.id, c.tg_user_id)
    assert before is not None and before.status == "succeeded" and not before.review
    await h.review_payment(s, payment.id)
    found = await b.payments.for_payer(s, payment.id, c.tg_user_id)
    assert found is not None and (found.status, found.review) == ("succeeded", True), found
    assert found.confirmation_url is None


@contract("Payments")
async def settle_extends_exactly_once(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id)
    payment = await open_payment(b, s, c, quote)
    confirmed = fact(payment, b.clock.now())
    first = await b.payments.settle(s, payment.id, confirmed)
    assert first.payment_id == payment.id and not first.repeated
    assert first.subscription_id is not None and first.grant_end is not None
    again = await b.payments.settle(s, payment.id, confirmed)
    assert again.repeated and again.subscription_id == first.subscription_id
    assert again.grant_end == first.grant_end
    sub = await b.subscriptions.get(s, c.id, first.subscription_id)
    assert sub is not None and sub.status == "active" and not sub.is_trial
    if first.state == "applied":
        assert sub.expires_at == first.grant_end
        assert first.grant_end - b.clock.now() <= timedelta(days=quote.grants_days)
    assert len(await b.subscriptions.list(s, c.id)) == 1
    paid = await b.payments.for_payer(s, payment.id, c.tg_user_id or 0)
    assert paid is not None and paid.status == "succeeded"


@contract("Payments")
async def concurrent_settles_extend_once(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    _, bought = await buy(h, s, c)
    assert bought.subscription_id is not None
    before = await b.subscriptions.get(s, c.id, bought.subscription_id)
    assert before is not None
    quote = await renew_quote(b, s, c.id, bought.subscription_id)
    payment = await open_payment(b, s, c, quote)
    confirmed = fact(payment, b.clock.now())
    results = await asyncio.gather(
        b.payments.settle(s, payment.id, confirmed), b.payments.settle(s, payment.id, confirmed)
    )
    assert sorted(r.repeated for r in results) == [False, True]
    after = await b.subscriptions.get(s, c.id, bought.subscription_id)
    assert after is not None
    if results[0].state == "applied":
        expected = max(b.clock.now(), before.expires_at) + timedelta(days=quote.grants_days)
        assert after.expires_at == expected


@contract("Payments")
async def settle_survives_a_temporary_failure(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    confirmed = fact(payment, b.clock.now())
    await h.fail_next(s, "settle")
    with raises(TemporaryFailure):
        await b.payments.settle(s, payment.id, confirmed)
    still = await b.payments.for_payer(s, payment.id, c.tg_user_id or 0)
    assert still is not None and still.status == "pending"
    assert await b.subscriptions.list(s, c.id) == []
    settled = await b.payments.settle(s, payment.id, confirmed)
    assert not settled.repeated and len(await b.subscriptions.list(s, c.id)) == 1


@contract("Payments")
async def settle_works_after_sales_close(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id))
    await h.close_sales(s)
    settled = await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    assert settled.payment_id == payment.id and settled.subscription_id is not None


@contract("Payments")
async def stars_refund_is_recorded_once(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    charge = f"stxExampleRefund{payment.id}"
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now(), charge))
    with raises(NotFound):
        await b.payments.mark_refunded(s, payment.id, "stxExampleOtherCharge")
    refunded = await b.payments.mark_refunded(s, payment.id, charge)
    assert refunded.id == payment.id and refunded.status == "refunded"
    again = await b.payments.mark_refunded(s, payment.id, charge)
    assert again.status == "refunded"
    assert len(await b.subscriptions.list(s, c.id)) == 1, "a refund keeps the subscription"


@contract("Payments")
async def redeem_refuses_an_order_that_needs_payment(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    owner, intruder = await customer(h, s), await customer(h, s)
    quote = await new_quote(b, s, owner.id)
    assert quote.total_kop > 0
    with raises(NotFound):
        await b.payments.redeem(s, intruder.id, quote.id, key(s))
    with raises(Conflict):
        await b.payments.redeem(s, owner.id, quote.id, key(s))
    assert await b.subscriptions.list(s, owner.id) == []


@contract("Payments")
async def downgrade_is_redeemed_without_a_payment(h: Harness) -> None:
    s = await h.new_shop()
    await capability(h, s, "tariff_change")
    b = h.backends(s)
    c = await customer(h, s)
    tariffs = await b.catalog.tariffs(s, c.id, "new", None)
    top = max(tariffs, key=lambda t: t.tier_level)
    request = QuoteRequest(purpose="new", option_id=top.options[0].id, tariff_id=top.id)
    payment = await open_payment(b, s, c, await b.catalog.quote(s, c.id, request))
    bought = await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    sub_id = bought.subscription_id
    assert sub_id is not None
    lower = [
        t
        for t in await b.catalog.tariffs(s, c.id, "change", sub_id)
        if t.tier_level < top.tier_level
    ]
    assert lower, "the standard shop has a lower tariff"
    change = QuoteRequest(purpose="change", tariff_id=lower[0].id, subscription_id=sub_id)
    quote = await b.catalog.quote(s, c.id, change)
    assert quote.kind == "downgrade"
    request_key = key(s)
    settled = await b.payments.redeem(s, c.id, quote.id, request_key)
    assert settled.payment_id is None and settled.kind == "downgrade"
    assert settled.state == "applied" and settled.subscription_id == sub_id
    assert await b.payments.redeem(s, c.id, quote.id, request_key) == settled
    sub = await b.subscriptions.get(s, c.id, sub_id)
    assert sub is not None and sub.tariff_id == lower[0].id


@contract("Payments")
async def a_quote_taken_before_the_hold_is_not_paid(h: Harness) -> None:
    """A renewal or a downgrade quoted before the hold is neither opened nor paid from the
    balance nor redeemed once the subscription is held (re-audit of 87e52e7).

    The core refuses its own buttons first; this holds at the port for an older button.
    """
    for state in h.hold_states():
        s = await h.new_shop()
        await h.store_raw_setting(s, "balance.enabled", False)
        b = h.backends(s)
        c = await customer(h, s)
        _, bought = await buy(h, s, c)
        sid = bought.subscription_id
        assert sid is not None
        renewal = await renew_quote(b, s, c.id, sid)
        await h.hold_subscription(s, sid, state)
        jobs = await h.jobs(s)
        with raises(*REFUSED):
            await open_payment(b, s, c, renewal)
        await h.store_raw_setting(s, "balance.enabled", True)
        await h.adjust_balance(s, c.id, renewal.total_kop, "Тест", f"adj_example_{state}")
        with raises(*REFUSED):
            await b.balance.pay(s, c.id, renewal.id, key(s))
        assert (await b.balance.account(s, c.id)).balance_kop == renewal.total_kop, state
        assert await h.jobs(s) == jobs, state


@contract("Payments")
async def a_downgrade_quoted_before_the_hold_is_not_redeemed(h: Harness) -> None:
    """«Подтвердить» of a downgrade quoted before the hold changes nothing (re-audit of 87e52e7)."""
    s = await h.new_shop()
    await capability(h, s, "tariff_change")
    b = h.backends(s)
    for state in h.hold_states():
        c = await customer(h, s)
        tariffs = await b.catalog.tariffs(s, c.id, "new", None)
        top = max(tariffs, key=lambda t: t.tier_level)
        request = QuoteRequest(purpose="new", option_id=top.options[0].id, tariff_id=top.id)
        payment = await open_payment(b, s, c, await b.catalog.quote(s, c.id, request))
        sid = (await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))).subscription_id
        assert sid is not None
        lower = min(await b.catalog.tariffs(s, c.id, "change", sid), key=lambda t: t.tier_level)
        change = QuoteRequest(purpose="change", tariff_id=lower.id, subscription_id=sid)
        quote = await b.catalog.quote(s, c.id, change)
        assert quote.kind == "downgrade"
        await h.hold_subscription(s, sid, state)
        jobs = await h.jobs(s)
        with raises(*REFUSED):
            await b.payments.redeem(s, c.id, quote.id, key(s))
        held = await b.subscriptions.get(s, c.id, sid)
        assert held is not None and held.tariff_id == top.id, state
        assert await h.jobs(s) == jobs, state


# MerchantGateway


@contract("MerchantGateway")
async def methods_have_minimums(h: Harness) -> None:
    s = await h.new_shop()
    methods = await h.backends(s).merchant.methods(s)
    assert methods, "the standard shop has a merchant method"
    assert len({m.id for m in methods}) == len(methods)
    assert all(m.title and m.min_kop >= 0 for m in methods)


@contract("MerchantGateway")
async def invoice_request_can_be_repeated(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id))
    first = await b.merchant.request_invoice(s, payment.id, NOTICE)
    again = await b.merchant.request_invoice(s, payment.id, NOTICE)
    assert first.status in ("ready", "preparing"), first
    if first.status == again.status == "ready":
        assert again.url == first.url
    with raises(NotFound):
        await h.backends(other).merchant.request_invoice(other, payment.id, NOTICE)


@contract("MerchantGateway")
async def check_reports_unpaid_then_paid(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id))
    await b.merchant.request_invoice(s, payment.id, NOTICE)
    unpaid = await b.merchant.request_check(s, payment.id)
    assert unpaid.status in ("checking", "unpaid"), unpaid
    with raises(NotFound):
        await h.backends(other).merchant.request_check(other, payment.id)
    await h.provider_paid(s, payment.id)
    paid = await b.merchant.request_check(s, payment.id)
    assert paid.status in ("checking", "paid"), paid
    if paid.status == "paid":
        assert paid.settlement is not None and paid.settlement.payment_id == payment.id
        again = await b.merchant.request_check(s, payment.id)
        assert again.status == "paid" and again.settlement is not None
        assert again.settlement.subscription_id == paid.settlement.subscription_id
        assert len(await b.subscriptions.list(s, c.id)) == 1
