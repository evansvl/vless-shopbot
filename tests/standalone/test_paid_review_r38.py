"""Row 3.8, commit 4e: a paid order the engine or the provider sent to review (R4, R6).

`Payment.review` is set for a payment the customer made whose order waits for the owner: the
engine's review states, a provider review after the confirmed payment, or a provisioning job
that stopped. `_status` keeps such an order paid (R6, lead decision L2): it is keyed on a
recorded paid `CheckoutEvent`, so a later expired or canceled event does not make it failed;
only a refund or a chargeback takes it back, and then the order shows as returned whatever the
provider reported after it (plan 10.16). A topup sent to review is never paid by its link
again (review of 7198499). Provider events go through the real `Payments.apply`.
"""

from __future__ import annotations

import asyncio
import itertools

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from shop_bot.integrations.payments.common import PaymentEvent
from shop_bot.port.models import Checkout
from shop_bot.standalone.balance import pending_topups_in
from shop_bot.standalone.payments import StandalonePayments
from vless_shopbot_core.errors import Conflict
from vless_shopbot_core.models import MessageRef, TopupRequest
from vless_shopbot_core.render import payment_link
from vless_shopbot_core.settings import ShopSettings
from vless_shopbot_core.testing.contracts._support import (
    customer,
    key,
    new_quote,
    open_payment,
)
from vless_shopbot_infrastructure.db import Account, Job, Order

NOTICE = MessageRef(chat_id=1, message_id=1)
REVIEWS = ("review", "locked")
REVERSALS = ("refund", "refunded", "chargeback")
EVENTS = ("paid", "expired", "canceled", "failed", *REVIEWS, *REVERSALS)
SETTINGS = ShopSettings.model_validate({"brand": {"name": "Example VPN"}})
_refs = itertools.count(1)


@pytest.fixture
async def shop(standalone_harness):
    scope = await standalone_harness.new_shop()
    return standalone_harness, scope, standalone_harness.shop(scope)


@pytest.fixture
async def balance_shop(shop):
    h, s, raw = shop
    await h.store_raw_setting(s, "balance.enabled", True)
    return shop


def ports(raw) -> StandalonePayments:
    return StandalonePayments(raw.ctx)


async def link_order(h, s):
    """A merchant order with its provider link: the checkout `apply` will match."""
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id))
    invoice = await b.merchant.request_invoice(s, payment.id, NOTICE)
    assert invoice.status == "ready", invoice
    return c, payment


async def link_topup(h, s, c, *, then_pay: bool = False):
    """A topup by link; `then_pay`: «Пополнить и оплатить» an order's quote (spec 4.13)."""
    b = h.backends(s)
    quote = (await new_quote(b, s, c.id)).id if then_pay else None
    request = TopupRequest(
        request_key=key(s), amount_kop=50_000, method="merchant", then_pay_quote_id=quote
    )
    payment = await b.balance.topup(s, c.id, request)
    invoice = await b.merchant.request_invoice(s, payment.id, NOTICE)
    assert invoice.status == "ready", invoice
    return payment


def apply(raw, payment_id: str, status: str) -> None:
    """The provider reports `status` for the order, as its webhook or a check would."""
    port = ports(raw)
    transport = port.transport()
    with raw.db.transaction() as session:
        checkout = session.get(Checkout, payment_id)
        provider, external = checkout.provider, checkout.external_id
        event = PaymentEvent(
            external_id=external,
            order_id=payment_id,
            amount_minor=checkout.amount_minor,
            currency=checkout.currency,
            status=status,
        )
    transport.apply(provider, event, on_state=port._on_state)


def paid(raw, payment_id: str) -> None:
    """The provider confirms the payment and the order is fulfilled (`Payments.fulfill`)."""
    apply(raw, payment_id, "paid")
    ports(raw).transport().fulfill(payment_id)
    with raw.db.transaction() as session:
        assert session.get(Order, payment_id).fulfilled_at is not None


async def seen(h, s, c, payment_id: str):
    found = await h.backends(s).payments.for_payer(s, payment_id, c.tg_user_id)
    assert found is not None
    return found


def expected(events: list[str]) -> tuple[str, bool]:
    """The reference table: (status, review) of an order after these provider events only.

    Without a reversal, a confirmed payment is paid whatever came before or after it (L2); a
    review event before or after it marks it for review. Without a payment the last terminal
    event decides; a review alone is failed (row 3.8, 4a). A refund or a chargeback reported
    last is the order's state. A confirmed payment taken back earlier stays returned whatever
    came after (plan 10.16): charged back if there was a chargeback, else refunded. A reversal
    without a confirmed payment leaves the order unpaid: failed.
    """
    seen_events = set(events)
    if events and events[-1] in ("refund", "refunded"):
        return "refunded", False
    if events and events[-1] == "chargeback":
        return "charged_back", False
    reversed_ = bool(seen_events & set(REVERSALS))
    if "paid" in seen_events and reversed_:
        return ("charged_back" if "chargeback" in seen_events else "refunded"), False
    if "paid" in seen_events and not reversed_:
        return "succeeded", bool(seen_events & set(REVIEWS))
    if reversed_ or seen_events & set(REVIEWS):
        return "failed", False
    terminal = [e for e in events if e in ("expired", "canceled", "failed")]
    if not terminal:
        return "pending", False
    return ("failed" if terminal[-1] == "failed" else "cancelled"), False


@pytest.mark.money
@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(events=st.lists(st.sampled_from(EVENTS), min_size=1, max_size=6))
def test_provider_events_in_any_order_match_the_reference_table(standalone_harness, events):
    asyncio.run(_events_case(standalone_harness, events))


async def _events_case(h, events) -> None:
    s = getattr(h, "r6_shop", None)  # one shop per harness, a new customer per example
    if s is None:
        s = h.r6_shop = await h.new_shop()
    raw = h.shop(s)
    c, payment = await link_order(h, s)
    for status in events:
        apply(raw, payment.id, status)
    found = await seen(h, s, c, payment.id)
    assert (found.status, found.review) == expected(events), events
    assert (found.confirmation_url is not None) == (found.status == "pending"), events
    if found.status != "pending":
        shown = payment_link(SETTINGS, found, None, now=h.backends(s).clock.now())
        assert not any("Оплатить" in b.text for row in shown.buttons for b in row), events


@pytest.mark.parametrize(
    "events",
    [
        ["paid", "review", "expired"],
        ["paid", "locked", "canceled"],
        ["review", "paid", "expired"],
        ["paid", "review", "failed"],
    ],
    ids=["review_then_expired", "locked_then_canceled", "review_first", "review_then_failed"],
)
async def test_a_late_expiry_never_fails_a_paid_order_on_review(shop, events):
    """L2: the latest provider status is expired or canceled; the payment stays received."""
    h, s, raw = shop
    c, payment = await link_order(h, s)
    for status in events:
        apply(raw, payment.id, status)
    found = await seen(h, s, c, payment.id)
    assert (found.status, found.review, found.confirmation_url) == ("succeeded", True, None)


PAID_REFUND_EXPIRED = [
    list(order) for order in itertools.permutations(["paid", "refund", "expired"])
] + [
    ["paid", "refunded", "canceled"],
    ["paid", "chargeback", "expired"],
    ["paid", "review", "refund", "expired"],
    # Both reversals, neither last: the chargeback is the order's state.
    ["paid", "refund", "chargeback", "expired"],
    ["paid", "chargeback", "refund", "canceled"],
]


@pytest.mark.money
@pytest.mark.parametrize("events", PAID_REFUND_EXPIRED, ids="-".join)
async def test_a_payment_taken_back_stays_returned_in_any_order_of_events(shop, events):
    """Plan 10.16: «оплачено → возврат → истёк» shows the order returned, not «Не удалось
    выполнить», in every order of the three events; no link and no pay button."""
    h, s, raw = shop
    c, payment = await link_order(h, s)
    for status in events:
        apply(raw, payment.id, status)
    found = await seen(h, s, c, payment.id)
    status = "charged_back" if "chargeback" in events else "refunded"
    assert (found.status, found.review, found.confirmation_url) == (status, False, None), events
    shown = payment_link(SETTINGS, found, None, now=h.backends(s).clock.now())
    assert not any("Оплатить" in b.text for row in shown.buttons for b in row), events


@pytest.mark.money
@pytest.mark.parametrize(
    "events",
    [["refund", "expired"], ["chargeback", "canceled"], ["refunded", "review"]],
    ids="-".join,
)
async def test_a_reversal_without_a_confirmed_payment_is_not_shown_as_returned(shop, events):
    """No paid event: nothing was taken back, the order stays unpaid and failed, no link."""
    h, s, raw = shop
    c, payment = await link_order(h, s)
    for status in events:
        apply(raw, payment.id, status)
    found = await seen(h, s, c, payment.id)
    assert (found.status, found.review, found.confirmation_url) == ("failed", False, None), events


@pytest.mark.money
async def test_a_refund_after_the_fulfilled_payment_wins_over_a_later_expiry(shop):
    """The fulfilled order: the refund stays the order's state after a late expired event."""
    h, s, raw = shop
    c, payment = await link_order(h, s)
    paid(raw, payment.id)
    apply(raw, payment.id, "refund")
    apply(raw, payment.id, "expired")
    found = await seen(h, s, c, payment.id)
    assert (found.status, found.review, found.confirmation_url) == ("refunded", False, None)


# Review of 892eb86: the provider's ledger events (refund amounts, disputes) decide over the
# checkout statuses. A won dispute restores the payment, a lost one stays charged back; only
# refunds covering the order make it refunded, a partial refund keeps it paid.

LATER = ("expired", "canceled", "paid", "failed", "review")
DISPUTE = "dp_example_1"


async def _ledger(raw, s, payment_id: str, step: str, amount_kop: int) -> None:
    port = ports(raw)
    if step == "dispute":
        await port.provider_event(s, payment_id, "dispute", DISPUTE, amount_kop)
    elif step == "dispute_won":
        await port.provider_event(s, payment_id, "dispute_won", DISPUTE, amount_kop)
    elif step == "refund_partial":
        await port.provider_event(s, payment_id, "refund", "re_example_part", 100)
    elif step == "refund_full":
        await port.provider_event(s, payment_id, "refund", "re_example_full", amount_kop)
    else:
        raise AssertionError(step)


LEDGER_CASES = [
    # (checkout statuses before, ledger steps, checkout statuses after, expected status)
    (["paid", "chargeback"], ["dispute", "dispute_won"], [], "succeeded"),
    (["paid", "chargeback"], ["dispute", "dispute_won"], ["expired"], "succeeded"),
    (["paid", "chargeback"], ["dispute", "dispute_won"], ["paid"], "succeeded"),
    (["paid", "chargeback"], ["dispute", "dispute_won"], ["canceled", "review"], "succeeded"),
    (["paid", "chargeback"], ["dispute"], [], "charged_back"),
    (["paid", "chargeback"], ["dispute"], ["expired"], "charged_back"),
    (["paid", "chargeback"], ["dispute"], ["paid"], "charged_back"),
    (["paid", "refund"], ["refund_partial"], [], "succeeded"),
    (["paid", "refund"], ["refund_partial"], ["expired"], "succeeded"),
    (["paid", "refunded"], ["refund_partial"], ["canceled"], "succeeded"),
    (["paid", "refund"], ["refund_full"], [], "refunded"),
    (["paid", "refund"], ["refund_full"], ["expired"], "refunded"),
    (["paid", "refund"], ["refund_partial", "refund_full"], ["expired"], "refunded"),
]


@pytest.mark.money
@pytest.mark.parametrize(
    "before,ledger,after,status",
    LEDGER_CASES,
    ids=["-".join(case[0] + case[1] + case[2]) for case in LEDGER_CASES],
)
async def test_disputes_and_refund_amounts_decide_over_checkout_statuses(
    shop, before, ledger, after, status
):
    h, s, raw = shop
    c, payment = await link_order(h, s)
    for event in before:
        apply(raw, payment.id, event)
    for step in ledger:
        await _ledger(raw, s, payment.id, step, payment.amount_kop)
    for event in after:
        apply(raw, payment.id, event)
    found = await seen(h, s, c, payment.id)
    assert (found.status, found.confirmation_url) == (status, None), (before, ledger, after)


LEDGER_STEPS = ("dispute", "dispute_won", "refund_partial", "refund_full")
MIXED_CASES = [
    # (provider events in their order: checkout statuses and ledger steps, expected status)
    (["paid", "refund", "refund_full", "chargeback", "dispute", "dispute_won"], "refunded"),
    (
        ["paid", "refund", "refund_full", "chargeback", "dispute", "dispute_won", "expired"],
        "refunded",
    ),
    (["paid", "refund", "refund_partial", "chargeback", "dispute", "dispute_won"], "succeeded"),
    (["paid", "chargeback", "dispute", "dispute_won", "refund", "refund_full"], "refunded"),
    (["paid", "chargeback", "dispute", "dispute_won", "refund", "refund_partial"], "succeeded"),
    (["paid", "chargeback", "dispute", "dispute_won", "refund_full", "expired"], "refunded"),
]


@pytest.mark.money
@pytest.mark.parametrize(
    "events,status", MIXED_CASES, ids=["-".join(case[0]) for case in MIXED_CASES]
)
async def test_refunds_before_and_after_a_won_dispute_are_counted(shop, events, status):
    """Re-audit of 132f164: a won dispute restores the payment only as far as refunds allow:
    a full refund before or after the win stays refunded, a partial one keeps it paid."""
    h, s, raw = shop
    c, payment = await link_order(h, s)
    for event in events:
        if event in LEDGER_STEPS:
            await _ledger(raw, s, payment.id, event, payment.amount_kop)
        else:
            apply(raw, payment.id, event)
    found = await seen(h, s, c, payment.id)
    assert (found.status, found.confirmation_url) == (status, None), events


@pytest.mark.money
@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    reversal=st.sampled_from(["chargeback", "refund", "refunded"]),
    outcome=st.sampled_from(["won", "lost", "partial", "full"]),
    later=st.lists(st.sampled_from(LATER), max_size=4),
)
def test_a_reversal_with_its_ledger_outcome_holds_after_any_later_status(
    standalone_harness, reversal, outcome, later
):
    """Property: after paid and a reversal, the ledger outcome (a won or lost dispute, a
    partial or full refund) is the status, whatever checkout statuses the provider sends later."""
    asyncio.run(_ledger_case(standalone_harness, reversal, outcome, later))


async def _ledger_case(h, reversal, outcome, later) -> None:
    s = getattr(h, "ledger_shop", None)
    if s is None:
        s = h.ledger_shop = await h.new_shop()
    raw = h.shop(s)
    c, payment = await link_order(h, s)
    apply(raw, payment.id, "paid")
    apply(raw, payment.id, reversal)
    steps = {
        "won": ["dispute", "dispute_won"],
        "lost": ["dispute"],
        "partial": ["refund_partial"],
        "full": ["refund_full"],
    }[outcome]
    for step in steps:
        await _ledger(raw, s, payment.id, step, payment.amount_kop)
    for event in later:
        apply(raw, payment.id, event)
    found = await seen(h, s, c, payment.id)
    if reversal == "chargeback":
        # The provider's chargeback stands unless the ledger's last dispute event was won.
        expected_status = "succeeded" if outcome == "won" else "charged_back"
    else:
        # A refund the provider reported: the recorded amounts decide whether it was whole; a
        # dispute recorded after it charges the order back, a won one leaves the refund.
        expected_status = {
            "won": "refunded",
            "lost": "charged_back",
            "partial": "succeeded",
            "full": "refunded",
        }[outcome]
    assert found.status == expected_status, (reversal, outcome, later)


async def test_recovery_that_gave_up_keeps_the_order_paid_on_review(shop):
    """`Payments.defer` after 24 attempts sends a paid checkout to manual review."""
    h, s, raw = shop
    c, payment = await link_order(h, s)
    apply(raw, payment.id, "paid")
    with raw.db.transaction() as session:
        session.get(Checkout, payment.id).attempts = 23
    ports(raw).transport().defer(payment.id, RuntimeError("provider down"))
    with raw.db.transaction() as session:
        checkout = session.get(Checkout, payment.id)
        assert (checkout.state, checkout.review) == ("manual_review", True)
    found = await seen(h, s, c, payment.id)
    assert (found.status, found.review) == ("succeeded", True)


@pytest.mark.parametrize("state", ["reconciliation_required", "refund_review"])
async def test_a_paid_order_the_engine_sent_to_review(shop, state):
    h, s, raw = shop
    c, payment = await link_order(h, s)
    paid(raw, payment.id)
    assert not (await seen(h, s, c, payment.id)).review
    with raw.db.transaction() as session:
        session.get(Order, payment.id).status = state
    found = await seen(h, s, c, payment.id)
    assert (found.status, found.review) == ("succeeded", True)


@pytest.mark.parametrize("state", ["review", "blocked", "failed", "done"])
async def test_a_stopped_provisioning_job_is_a_review(shop, state):
    h, s, raw = shop
    c, payment = await link_order(h, s)
    paid(raw, payment.id)
    with raw.db.transaction() as session:
        job = session.query(Job).filter(Job.key == "provision:" + payment.id).one()
        job.state = state
    found = await seen(h, s, c, payment.id)
    assert (found.status, found.review) == ("succeeded", state != "done")


async def test_a_balance_paid_order_with_a_stopped_provisioning_is_a_review(balance_shop):
    h, s, raw = balance_shop
    b = h.backends(s)
    c = await customer(h, s)
    await h.adjust_balance(s, c.id, 100_000, "Тест", "adj_example_r38")
    quote = await new_quote(b, s, c.id)
    settled = await b.balance.pay(s, c.id, quote.id, key(s))
    assert not (await seen(h, s, c, settled.payment_id)).review
    with raw.db.transaction() as session:
        job = session.query(Job).filter(Job.key == "provision:" + settled.payment_id).one()
        job.state = "review"
    found = await seen(h, s, c, settled.payment_id)
    assert (found.method, found.status, found.review) == ("balance", "succeeded", True)


# A topup sent to review (review of 7198499, item 1)


def balance_kop(raw, customer_id: str) -> int:
    with raw.db.transaction() as session:
        return session.get(Account, int(customer_id)).balance_kop


@pytest.mark.parametrize("event", REVIEWS)
async def test_an_unpaid_topup_on_review_offers_no_link_anywhere(balance_shop, event):
    h, s, raw = balance_shop
    c = await customer(h, s)
    topup = await link_topup(h, s, c, then_pay=True)
    assert (await seen(h, s, c, topup.id)).confirmation_url is not None
    with raw.db.transaction() as session:
        assert [t.id for t in pending_topups_in(session, int(c.id))] == [topup.id]
    apply(raw, topup.id, event)
    found = await seen(h, s, c, topup.id)
    assert (found.status, found.confirmation_url, found.review) == ("failed", None, False)
    with raw.db.transaction() as session:
        assert [t.id for t in pending_topups_in(session, int(c.id))] == []
    # The delayed link notice (`render.payment_link`) has no «Оплатить» either.
    shown = payment_link(SETTINGS, found, None, now=h.backends(s).clock.now())
    assert not any("Оплатить" in b.text for row in shown.buttons for b in row)
    with pytest.raises(Conflict):  # «Платёж требует сверки»: no new link
        await h.backends(s).merchant.request_invoice(s, topup.id, NOTICE)


async def test_a_topup_paid_after_its_review_is_received_not_credited(balance_shop):
    h, s, raw = balance_shop
    c = await customer(h, s)
    topup = await link_topup(h, s, c)
    before = balance_kop(raw, c.id)
    apply(raw, topup.id, "review")
    apply(raw, topup.id, "paid")
    found = await seen(h, s, c, topup.id)
    assert (found.status, found.review, found.confirmation_url) == ("succeeded", True, None)
    assert balance_kop(raw, c.id) == before, "the owner decides before it is credited"
