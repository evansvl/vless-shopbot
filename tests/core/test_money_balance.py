"""Main balance money rules (spec 4.13): examples per rule, properties and a state machine."""

import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)

from vless_shopbot_core.errors import (
    Conflict,
    InsufficientFunds,
    InvalidInput,
    Stale,
)
from vless_shopbot_core.models import LedgerEntry, QuoteLine, TopupRequest
from vless_shopbot_core.money.balance import (
    BalanceEntry,
    BalancePayment,
    KeepOnBalance,
    ManualReview,
    RefundEvent,
    Requote,
    Reversal,
    ThenPay,
    ThenPaySnapshot,
    TopupPayment,
    balance_of,
    balance_refund,
    charge_order,
    decide_then_pay,
    dispute_won,
    history_page,
    owner_adjustment,
    payment_route,
    pending_then_pay,
    plan_topup,
    settle_topup,
    stars_for_kop,
    stars_topup_max_kop,
    superseded_then_pay,
    then_pay_request_key,
    topup_and_pay_amount,
    topup_reversal,
    unrecorded,
    won_ref,
)
from vless_shopbot_core.money.bonuses import BonusEntry, bonus_balance, on_transition, reserve
from vless_shopbot_core.money.stars import MAX_INVOICE_STARS

MIN = 100  # min_payment_kop (spec 3.7)
T0 = datetime(2026, 11, 30, 12, tzinfo=UTC)


def _topup(credit=10_000, status="pending", then_pay=None, shortfall=0, id="t1"):
    return TopupPayment(id, "c1", status, credit, then_pay, shortfall)


def _req(amount, method="merchant"):
    return TopupRequest(request_key="tg:shop:1", amount_kop=amount, method=method)


# Rows and keys


def test_balance_entry_sign_and_required_fields():
    assert BalanceEntry("c", "topup", 100, "p").key == ("p", "topup", "")
    assert BalanceEntry("c", "refund", 100, "p", ref="r1").key == ("p", "refund", "r1")
    for bad in (
        dict(kind="topup", amount_kop=-1, payment_id="p"),
        dict(kind="charge", amount_kop=1, payment_id="p"),
        dict(kind="refund", amount_kop=1, payment_id="p"),  # no ref
        dict(kind="reversal", amount_kop=1, payment_id="p", ref="x"),
        dict(kind="topup", amount_kop=0, payment_id="p"),
        dict(kind="charge", amount_kop=-1, payment_id=None),
        dict(kind="adjustment", amount_kop=1, payment_id=None, ref="a"),  # no comment
        dict(kind="adjustment", amount_kop=1, payment_id="p", ref="a", comment="x", created_by="u"),
    ):
        with pytest.raises(ValueError):
            BalanceEntry("c", **bad)


def test_unrecorded_drops_known_and_repeated_keys():
    a = BalanceEntry("c", "topup", 100, "p")
    b = BalanceEntry("c", "charge", -50, "q")
    assert unrecorded([a, a, b], [a.key]) == (b,)


# Topup: spec 4.13 «пополнение»


def test_topup_refused_while_balance_is_off():
    with pytest.raises(Conflict) as caught:
        plan_topup(_req(10_000), balance_enabled=False, min_payment_kop=MIN)
    assert caught.value.code == "balance_disabled"


def test_merchant_topup_minimum_is_min_payment_kop_and_the_method_minimum():
    with pytest.raises(InvalidInput):
        plan_topup(_req(99), balance_enabled=True, min_payment_kop=MIN)
    plan = plan_topup(_req(100), balance_enabled=True, min_payment_kop=MIN)
    assert (plan.credit_kop, plan.amount_kop, plan.amount_stars) == (100, 100, None)
    with pytest.raises(InvalidInput):
        plan_topup(_req(4_999), balance_enabled=True, min_payment_kop=MIN, merchant_min_kop=5_000)


def test_stars_topup_starts_at_one_star_and_credits_whole_stars():
    rate = Decimal("1.5")  # 150 kop a star
    plan = plan_topup(_req(1, "stars"), balance_enabled=True, min_payment_kop=MIN, stars_rate=rate)
    assert (plan.amount_stars, plan.credit_kop) == (1, 150)
    plan = plan_topup(
        _req(1_000, "stars"), balance_enabled=True, min_payment_kop=MIN, stars_rate=rate
    )
    assert (plan.amount_stars, plan.credit_kop) == (7, 1_050)  # 6.67 stars up to 7
    with pytest.raises(Conflict):
        plan_topup(_req(1_000, "stars"), balance_enabled=True, min_payment_kop=MIN)


@given(amount=st.integers(1, 10**8), rate=st.decimals(Decimal("0.01"), Decimal(10_000), places=6))
def test_stars_credit_covers_the_request_within_one_star(amount, rate):
    request = _req(amount, "stars")
    if math.ceil(Fraction(amount) / (Fraction(rate) * 100)) > MAX_INVOICE_STARS:
        with pytest.raises(InvalidInput) as caught:
            plan_topup(request, balance_enabled=True, min_payment_kop=MIN, stars_rate=rate)
        assert caught.value.code == "topup_stars_limit"
        return
    plan = plan_topup(request, balance_enabled=True, min_payment_kop=MIN, stars_rate=rate)
    assert 1 <= plan.amount_stars <= MAX_INVOICE_STARS
    assert amount <= plan.credit_kop < amount + rate * 100


def test_a_stars_topup_fits_one_telegram_invoice():
    """Telegram takes at most 100 000 stars in one invoice (the old bot's limit, review B5)."""
    rate = Decimal("1.5")
    at_limit = MAX_INVOICE_STARS * 150
    plan = plan_topup(
        _req(at_limit, "stars"), balance_enabled=True, min_payment_kop=MIN, stars_rate=rate
    )
    assert (plan.amount_stars, plan.credit_kop) == (MAX_INVOICE_STARS, at_limit)
    with pytest.raises(InvalidInput) as caught:
        plan_topup(
            _req(at_limit + 1, "stars"), balance_enabled=True, min_payment_kop=MIN, stars_rate=rate
        )
    assert caught.value.code == "topup_stars_limit"
    # The refusal reaches the customer: grouped digits as money elsewhere, and the comma.
    assert caught.value.message == "Звёздами можно пополнить не больше, чем на 100 000 ⭐ за раз."


@given(rate=st.decimals(Decimal("0.01"), Decimal(10_000), places=6))
def test_the_largest_stars_topup_is_one_invoice(rate):
    """The bot shows this sum as the stars maximum: it fits one invoice, a kopeck more not."""
    largest = stars_topup_max_kop(rate)
    assert stars_for_kop(largest, rate) <= MAX_INVOICE_STARS < stars_for_kop(largest + 1, rate)
    plan_topup(_req(largest, "stars"), balance_enabled=True, min_payment_kop=MIN, stars_rate=rate)


def test_the_largest_stars_topup_at_the_example_rate():
    assert stars_topup_max_kop(Decimal("1.5")) == 15_000_000


def test_topup_by_an_unknown_method_is_refused():
    request = TopupRequest(request_key="k", amount_kop=10_000, method="balance")  # type: ignore[arg-type]
    with pytest.raises(InvalidInput):
        plan_topup(request, balance_enabled=True, min_payment_kop=MIN, stars_rate=Decimal(2))


def test_topup_takes_no_promo_bonus_or_discount():
    """The plan has no input for them and credits exactly what is paid (spec 3.3 payments)."""
    plan = plan_topup(_req(12_345), balance_enabled=True, min_payment_kop=MIN)
    assert plan.credit_kop == plan.amount_kop == 12_345


def test_topup_and_pay_amount_is_the_shortfall_but_not_below_the_minimum():
    assert topup_and_pay_amount(30, "merchant", min_payment_kop=MIN) == 100
    assert topup_and_pay_amount(5_000, "merchant", min_payment_kop=MIN) == 5_000
    assert topup_and_pay_amount(30, "stars", min_payment_kop=MIN) == 30


def test_new_top_up_and_pay_cancels_only_pending_ones_with_then_pay():
    snap = ThenPaySnapshot("q", 5_000)
    topups = [
        _topup(id="a", then_pay=snap),
        _topup(id="b"),
        _topup(id="c", then_pay=snap, status="succeeded"),
        _topup(id="d", then_pay=snap),
    ]
    assert superseded_then_pay(topups) == ("a", "d")


def test_settled_topup_credits_once():
    settled = settle_topup(_topup(), balance_kop=0, bonus_balance_kop=0)
    assert settled.entries == (BalanceEntry("c1", "topup", 10_000, "t1"),)
    assert settled.then_pay is None
    assert (
        settle_topup(_topup(status="succeeded"), balance_kop=0, bonus_balance_kop=0).entries == ()
    )


def test_late_topup_success_is_credited_too():
    for prev in ("cancelled", "failed"):
        settled = settle_topup(_topup(status=prev), balance_kop=0, bonus_balance_kop=0)
        assert [e.kind for e in settled.entries] == ["topup"]


def test_won_dispute_writes_nothing():
    settled = settle_topup(_topup(status="charged_back"), balance_kop=0, bonus_balance_kop=0)
    assert settled.entries == () and settled.then_pay is None


# «Пополнить и оплатить»


SNAP = ThenPaySnapshot("q1", 8_000, 2_000)


def _settle(prev="pending", balance=0, bonus=5_000, requote=Requote(8_000, 2_000), ok=True):
    return settle_topup(
        _topup(status=prev, then_pay=SNAP),
        balance_kop=balance,
        bonus_balance_kop=bonus,
        requote=requote,
        order_available=ok,
    )


def test_then_pay_runs_on_pending_to_succeeded_with_a_matching_requote():
    settled = _settle()
    assert settled.then_pay == ThenPay("then_pay:t1", "q1", 8_000, 2_000)
    assert then_pay_request_key("t1") == "then_pay:t1"


def test_then_pay_keeps_money_on_the_balance_otherwise():
    assert _settle(prev="cancelled").then_pay == KeepOnBalance("late_success")
    assert _settle(prev="failed").then_pay == KeepOnBalance("late_success")
    assert _settle(ok=False).then_pay == KeepOnBalance("order_unavailable")
    assert _settle(requote=None).then_pay == KeepOnBalance("order_unavailable")
    assert _settle(requote=Requote(8_100, 2_000)).then_pay == KeepOnBalance("price_changed")
    assert _settle(requote=Requote(8_000, 1_900)).then_pay == KeepOnBalance("price_changed")
    assert _settle(bonus=1_000).then_pay == KeepOnBalance("bonus_changed")
    for settled in (_settle(prev="cancelled"), _settle(ok=False)):
        assert [e.kind for e in settled.entries] == ["topup"]


def test_then_pay_compares_the_whole_result():
    """A promo that no longer applies keeps the money even when the total stays the same."""
    promo = (QuoteLine("base", 10_000), QuoteLine("promo", -2_000))
    welcome = (QuoteLine("base", 10_000), QuoteLine("welcome", -2_000))
    snap = ThenPaySnapshot("q1", 8_000, 0, "promo-1", promo)
    topup = _topup(then_pay=snap)

    def decide(requote):
        return decide_then_pay(
            topup,
            "pending",
            balance_kop=10_000,
            bonus_balance_kop=0,
            requote=requote,
            order_available=True,
        )

    assert isinstance(decide(Requote(8_000, 0, "promo-1", promo)), ThenPay)
    assert decide(Requote(8_000, 0, None, welcome)) == KeepOnBalance("price_changed")
    assert decide(Requote(8_000, 0, "promo-1", welcome)) == KeepOnBalance("price_changed")
    assert decide(Requote(10_000, 0, None, promo[:1])) == KeepOnBalance("price_changed")


def test_then_pay_counts_the_topup_credit_toward_the_balance():
    small = settle_topup(
        _topup(credit=5_000, then_pay=SNAP),
        balance_kop=2_999,
        bonus_balance_kop=5_000,
        requote=Requote(8_000, 2_000),
        order_available=True,
    )
    assert small.then_pay == KeepOnBalance("insufficient_balance")
    enough = decide_then_pay(
        _topup(credit=5_000, then_pay=SNAP),
        "pending",
        balance_kop=8_000,
        bonus_balance_kop=2_000,
        requote=Requote(8_000, 2_000),
        order_available=True,
    )
    assert isinstance(enough, ThenPay)


def test_repeated_success_does_not_run_then_pay_again():
    assert _settle(prev="succeeded").then_pay is None
    assert _settle(prev="succeeded").entries == ()


# Paying from the balance


def test_route_with_balance_on_and_off():
    assert payment_route(0, 0, balance_enabled=True).route == "redeem"
    assert payment_route(5_000, 5_000, balance_enabled=True).route == "balance"
    short = payment_route(5_000, 1_000, balance_enabled=True)
    assert (short.route, short.shortfall_kop) == ("topup_and_pay", 4_000)
    assert payment_route(5_000, 5_000, balance_enabled=False).route == "balance"
    assert payment_route(5_000, 4_999, balance_enabled=False).route == "invoice"
    assert payment_route(5_000, 0, balance_enabled=False).route == "invoice"


def _charge(**changes):
    args = dict(
        customer_id="c1",
        payment_id="p",
        balance_kop=0,
        bonus_balance_kop=0,
        total_kop=1,
        bonus_kop=0,
        bonus_cap=100,
        pending_topups=(),
        paying_topup_id=None,
    )
    return args | changes


def test_bonus_cap_and_pending_topups_are_required():
    args = _charge(balance_kop=100)
    for name in ("bonus_cap", "pending_topups", "bonus_kop", "paying_topup_id"):
        with pytest.raises(TypeError):
            charge_order(**{k: v for k, v in args.items() if k != name})


def test_balance_payment_cancels_pending_top_up_and_pay():
    """Topup A waits; the customer tops up via B and pays from the balance; A succeeds late."""
    snap = ThenPaySnapshot("q1", 8_000)
    a = _topup(id="a", credit=8_000, then_pay=snap)
    other = TopupPayment("x", "someone", "pending", 8_000, snap)
    plain = _topup(id="b", credit=8_000)
    charge = charge_order(
        **_charge(balance_kop=8_000, total_kop=8_000, pending_topups=(a, other, plain))
    )
    assert charge.cancel_topups == ("a",) == pending_then_pay([a, other, plain], "c1")
    late = settle_topup(
        replace(a, status="cancelled"),
        balance_kop=0,
        bonus_balance_kop=0,
        requote=Requote(8_000),
        order_available=True,
    )
    assert late.then_pay == KeepOnBalance("late_success")
    assert [e.kind for e in late.entries] == ["topup"]


def test_then_pay_charge_does_not_cancel_its_own_topup():
    """The caller may still see the paying topup pending when then_pay charges."""
    snap = ThenPaySnapshot("q1", 8_000)
    paying = _topup(id="a", credit=8_000, then_pay=snap)
    older = _topup(id="z", credit=8_000, then_pay=snap)
    charge = charge_order(
        **_charge(
            balance_kop=8_000,
            total_kop=8_000,
            pending_topups=(paying, older),
            paying_topup_id="a",
        )
    )
    assert charge.cancel_topups == ("z",)


def test_charge_writes_charge_and_bonus_spend():
    charge = charge_order(
        customer_id="c",
        payment_id="p",
        balance_kop=10_000,
        bonus_balance_kop=3_000,
        total_kop=7_000,
        bonus_kop=3_000,
        bonus_cap=30,
        pending_topups=(),
        paying_topup_id=None,
    )
    assert charge.entry == BalanceEntry("c", "charge", -7_000, "p")
    assert charge.bonus == BonusEntry("c", "spend", -3_000, "p")


def test_charge_has_no_minimum():
    charge = charge_order(**_charge(balance_kop=50, total_kop=1))
    assert charge.entry.amount_kop == -1 and charge.bonus is None


def test_charge_reports_the_shortfall():
    with pytest.raises(InsufficientFunds) as caught:
        charge_order(**_charge(balance_kop=1_000, total_kop=5_000))
    assert caught.value.shortfall_kop == 4_000


def test_charge_refuses_bonuses_above_the_cap_or_the_bonus_balance():
    with pytest.raises(Stale):
        charge_order(
            customer_id="c",
            payment_id="p",
            balance_kop=10_000,
            bonus_balance_kop=5_000,
            total_kop=6_999,
            bonus_kop=3_001,
            bonus_cap=30,
            pending_topups=(),
            paying_topup_id=None,
        )
    with pytest.raises(Stale):
        charge_order(
            customer_id="c",
            payment_id="p",
            balance_kop=10_000,
            bonus_balance_kop=-5,
            total_kop=5_000,
            bonus_kop=100,
            bonus_cap=100,
            pending_topups=(),
            paying_topup_id=None,
        )
    with pytest.raises(ValueError):
        charge_order(**_charge(balance_kop=10, total_kop=0))


# Refund of an order to the balance


def _order(amount=5_000, refunded=0, status="succeeded"):
    return BalancePayment("o1", "payer", amount, status, refunded)


def test_partial_and_full_balance_refund():
    first = balance_refund(_order(), 2_000, "r1")
    assert first.entry == BalanceEntry("payer", "refund", 2_000, "o1", ref="r1")
    assert (first.refunded_kop, first.status) == (2_000, "succeeded")
    second = balance_refund(_order(refunded=2_000), 3_000, "r2", recorded_refs={"r1"})
    assert (second.refunded_kop, second.status) == (5_000, "refunded")


def test_refund_never_exceeds_paid_minus_refunded():
    with pytest.raises(InvalidInput):
        balance_refund(_order(refunded=2_000), 3_001, "r2")
    with pytest.raises(InvalidInput):
        balance_refund(_order(), 0, "r2")
    with pytest.raises(Conflict):
        balance_refund(_order(refunded=5_000, status="refunded"), 1, "r3")


def test_repeated_refund_id_changes_nothing():
    again = balance_refund(
        _order(refunded=5_000, status="refunded"), 5_000, "r1", recorded_refs={"r1"}
    )
    assert again.entry is None and (again.refunded_kop, again.status) == (5_000, "refunded")


# Provider refund or dispute of a topup


def _reverse(topup, amount, ref, kind="refund", balance=10_000, before=0, refs=()):
    return topup_reversal(
        topup,
        amount,
        ref,
        kind=kind,
        balance_kop=balance,
        reversed_before_kop=before,
        recorded_refs=refs,
    )


def test_reversal_takes_the_whole_refund_while_the_balance_holds_it():
    rev = _reverse(_topup(status="succeeded"), 4_000, "rf1")
    assert rev.event == RefundEvent("t1", "rf1", "refund", 4_000, 4_000, 0)
    assert rev.entry == BalanceEntry("c1", "reversal", -4_000, "t1", ref="rf1")
    assert (rev.reversed_kop, rev.shortfall_kop, rev.balance_shortfall_kop) == (4_000, 0, 0)


def test_reversal_is_capped_by_the_balance_and_records_the_shortfall():
    rev = _reverse(_topup(status="succeeded"), 10_000, "rf1", balance=3_000)
    assert (rev.reversed_kop, rev.shortfall_kop, rev.ignored_kop) == (3_000, 7_000, 0)
    assert rev.balance_shortfall_kop == 7_000
    empty = _reverse(_topup(status="succeeded"), 10_000, "rf1", balance=0)
    assert empty.entry is None and empty.shortfall_kop == 10_000
    assert empty.event == RefundEvent("t1", "rf1", "refund", 10_000, 0, 10_000)


def test_dispute_after_partial_refund_is_a_separate_row_and_owes_only_the_rest():
    first = _reverse(_topup(status="refunded"), 4_000, "refund-1")
    dispute = _reverse(
        _topup(status="charged_back"),
        10_000,
        "dispute-1",
        kind="dispute",
        balance=6_000,
        before=4_000,
        refs={"refund-1"},
    )
    assert first.entry is not None and dispute.entry is not None
    assert first.entry.key != dispute.entry.key
    assert (dispute.reversed_kop, dispute.shortfall_kop, dispute.ignored_kop) == (6_000, 0, 4_000)
    assert dispute.event == RefundEvent("t1", "dispute-1", "dispute", 10_000, 6_000, 0)


def test_reversal_needs_the_recorded_refs_and_the_kind():
    for missing in ("recorded_refs", "kind"):
        args = dict(kind="refund", balance_kop=0, reversed_before_kop=0, recorded_refs=())
        del args[missing]
        with pytest.raises(TypeError):
            topup_reversal(_topup(status="succeeded"), 100, "rf", **args)


def test_refund_event_amounts_are_non_negative_and_the_kind_gives_the_sign():
    assert RefundEvent("t", "d:won", "dispute_won", 10, 7, 3).sign == -1
    assert RefundEvent("t", "d", "dispute", 10, 7, 3).sign == 1
    for bad in (
        ("refund", 10, -1, 0),
        ("refund", 10, 0, -1),
        ("refund", 0, 0, 0),
        ("refund", 10, 8, 3),
        ("payout", 10, 1, 1),
    ):
        with pytest.raises(ValueError):
            RefundEvent("t", "r", *bad)
    with pytest.raises(ValueError):
        RefundEvent("t", "d", "dispute_won", 10, 1, 1)  # a won event has the :won ref


def test_repeated_reversal_at_a_higher_balance_writes_nothing():
    """At balance 0 only the event is written; a repeat after a new topup takes nothing."""
    first = _reverse(_topup(status="refunded"), 10_000, "rf1", balance=0)
    assert first.entry is None and first.event is not None
    events = {first.event.key: first.event}
    again = _reverse(
        _topup(status="refunded", shortfall=first.balance_shortfall_kop),
        10_000,
        "rf1",
        balance=50_000,
        refs={ref for _, ref in events},
    )
    assert again.entry is None and again.event is None
    assert (again.reversed_kop, again.shortfall_kop, again.balance_shortfall_kop) == (
        0,
        0,
        10_000,
    )


def test_won_dispute_returns_what_the_dispute_took():
    """Dispute, then other money moves, then won: the state before the dispute plus the move."""
    topup = _topup(credit=10_000, status="succeeded")
    balance = 10_000 - 3_000  # 3 000 spent before the dispute
    dispute = _reverse(topup, 10_000, "dsp1", kind="dispute", balance=balance)
    assert (dispute.reversed_kop, dispute.shortfall_kop) == (7_000, 3_000)
    balance += dispute.entry.amount_kop + 500  # an adjustment in between
    disputed = replace(topup, status="charged_back", balance_shortfall_kop=3_000)
    won = dispute_won(disputed, dispute.event, recorded_refs={"dsp1"})
    assert won.entry == BalanceEntry("c1", "dispute_won", 7_000, "t1", ref="dsp1")
    assert won.event == RefundEvent("t1", "dsp1:won", "dispute_won", 10_000, 7_000, 3_000)
    assert balance + won.entry.amount_kop == 7_000 + 500
    assert won.balance_shortfall_kop == 0
    won_topup = replace(disputed, status="succeeded", balance_shortfall_kop=0)
    again = dispute_won(won_topup, dispute.event, recorded_refs={"dsp1", "dsp1:won"})
    assert again.entry is None and again.event is None and again.balance_shortfall_kop == 0


def test_won_dispute_without_a_recorded_dispute_does_nothing():
    topup = _topup(status="charged_back", shortfall=1_000)
    won = dispute_won(topup, None, recorded_refs=())
    assert (won.entry, won.event, won.balance_shortfall_kop) == (None, None, 1_000)
    with pytest.raises(ValueError):
        dispute_won(topup, RefundEvent("other", "dsp", "dispute", 1, 1, 0), recorded_refs=())


def test_a_provider_refund_is_never_won():
    refund = _reverse(_topup(status="succeeded"), 4_000, "refund-77").event
    with pytest.raises(ValueError):
        dispute_won(_topup(status="refunded"), refund, recorded_refs={"refund-77"})
    with pytest.raises(ValueError):
        dispute_won(_topup(status="charged_back"), refund, recorded_refs={"refund-77"})


def test_a_dispute_is_won_only_on_a_charged_back_topup():
    dispute = RefundEvent("t1", "dsp", "dispute", 1_000, 1_000, 0)
    for status in ("succeeded", "refunded", "pending"):
        with pytest.raises(ValueError):
            dispute_won(_topup(status=status), dispute, recorded_refs={"dsp"})


def test_won_dispute_that_took_nothing_only_clears_the_shortfall():
    topup = _topup(status="charged_back", shortfall=10_000)
    dispute = RefundEvent("t1", "dsp", "dispute", 10_000, 0, 10_000)
    won = dispute_won(topup, dispute, recorded_refs=("dsp",))
    assert won.entry is None and won.balance_shortfall_kop == 0
    assert won.event == RefundEvent("t1", "dsp:won", "dispute_won", 10_000, 0, 10_000)


def test_dispute_replayed_after_a_win_goes_to_manual_review():
    topup = _topup(credit=10_000, status="succeeded")
    first = _reverse(topup, 10_000, "d1", kind="dispute")
    won = dispute_won(replace(topup, status="charged_back"), first.event, recorded_refs={"d1"})
    refs = {"d1", won.event.ref}
    replay = _reverse(topup, 10_000, "d1", kind="dispute", refs=refs)
    assert replay == ManualReview("t1", "d1", "dispute_after_win")
    # a provider refund with that id is just a repeat
    assert _reverse(topup, 10_000, "d1", refs=refs).event is None


def test_new_dispute_after_a_win_is_processed_normally():
    topup = _topup(credit=10_000, status="succeeded")
    refs = {"d1", "d1:won"}
    second = _reverse(topup, 4_000, "d2", kind="dispute", refs=refs)
    assert second.event == RefundEvent("t1", "d2", "dispute", 4_000, 4_000, 0)
    assert second.entry == BalanceEntry("c1", "reversal", -4_000, "t1", ref="d2")


def test_provider_ref_with_the_reserved_won_suffix_is_rejected():
    for kind in ("refund", "dispute"):
        with pytest.raises(ValueError):
            _reverse(_topup(status="succeeded"), 100, "d1:won", kind=kind)
        with pytest.raises(ValueError):  # not a silent repeat of the recorded won event
            _reverse(_topup(status="succeeded"), 100, "d1:won", kind=kind, refs={"d1", "d1:won"})


def test_reversal_of_an_unpaid_topup_is_a_bug():
    with pytest.raises(ValueError):
        _reverse(_topup(), 100, "rf")


# Owner adjustment


def test_adjustment_needs_a_comment_and_never_goes_below_zero():
    entry = owner_adjustment(
        customer_id="c",
        balance_kop=1_000,
        delta_kop=-1_000,
        comment=" fix ",
        actor_id="u",
        ref="a1",
    )
    assert (entry.kind, entry.amount_kop, entry.comment, entry.created_by) == (
        "adjustment",
        -1_000,
        "fix",
        "u",
    )
    assert entry.key == (None, "adjustment", "a1")
    with pytest.raises(InsufficientFunds) as caught:
        owner_adjustment(
            customer_id="c", balance_kop=1_000, delta_kop=-1_001, comment="x", actor_id="u", ref="a"
        )
    assert caught.value.shortfall_kop == 1
    for comment, delta in (("", 5), ("  ", 5), ("x", 0)):
        with pytest.raises(InvalidInput):
            owner_adjustment(
                customer_id="c",
                balance_kop=0,
                delta_kop=delta,
                comment=comment,
                actor_id="u",
                ref="a",
            )


def test_system_adjustment_has_no_author_but_a_comment():
    entry = owner_adjustment(
        customer_id="c",
        balance_kop=0,
        delta_kop=12_345,
        comment="credit_balance transfer",
        actor_id=None,
        ref="migration:c",
    )
    assert entry.created_by is None and entry.amount_kop == 12_345
    with pytest.raises(ValueError):
        BalanceEntry("c", "adjustment", 5, None, ref="a", comment=" ", created_by=None)


# History


def _row(i, account, minutes):
    return LedgerEntry(str(i), account, "topup", 100, T0 + timedelta(minutes=minutes))


def test_history_merges_balance_and_bonus_rows_newest_first():
    rows = [
        _row(1, "balance", 0),
        _row(1, "bonus", 1),
        _row(2, "balance", 2),
        _row(10, "balance", 2),
    ]
    page = history_page(rows, limit=10)
    assert [(e.account, e.id) for e in page.entries] == [
        ("balance", "10"),
        ("balance", "2"),
        ("bonus", "1"),
        ("balance", "1"),
    ]
    assert page.next_cursor is None


def test_history_tie_puts_the_charge_above_its_bonus_spend():
    """One transaction: charge and spend share created_at; balance row first, then larger id."""
    at = T0
    rows = [
        LedgerEntry("7", "bonus", "spend", -300, at),
        LedgerEntry("5", "balance", "charge", -700, at),
        LedgerEntry("4", "balance", "topup", 1_000, at),
        LedgerEntry("9", "bonus", "referral", 50, at - timedelta(seconds=1)),
    ]
    page = history_page(rows, limit=2)
    assert [(e.account, e.id) for e in page.entries] == [("balance", "5"), ("balance", "4")]
    rest = history_page(rows, page.next_cursor, limit=2)
    assert [(e.account, e.id) for e in rest.entries] == [("bonus", "7"), ("bonus", "9")]


def test_history_bad_cursor():
    with pytest.raises(InvalidInput):
        history_page([], cursor="garbage")


ledger_rows = st.lists(
    st.builds(
        _row,
        st.integers(1, 10_000),
        st.sampled_from(["balance", "bonus"]),
        st.integers(0, 5),
    ),
    unique_by=lambda e: (e.account, e.id),
    max_size=40,
)


@given(rows=ledger_rows, limit=st.integers(1, 12))
def test_history_pages_cover_every_row_once_newest_first(rows, limit):
    seen: list[LedgerEntry] = []
    cursor = None
    while True:
        page = history_page(rows, cursor, limit)
        assert len(page.entries) <= limit
        seen.extend(page.entries)
        cursor = page.next_cursor
        if cursor is None:
            break
    assert sorted(seen, key=lambda e: (e.account, e.id)) == sorted(
        rows, key=lambda e: (e.account, e.id)
    )
    assert len(seen) == len(rows)
    stamps = [e.created_at for e in seen]
    assert stamps == sorted(stamps, reverse=True)


# State machine: any sequence of balance operations keeps the money rules


amounts = st.integers(1, 50_000)


class BalanceMachine(RuleBasedStateMachine):
    """One customer's main and bonus balances under every operation of spec 4.13 and 4.5."""

    @initialize()
    def start(self):
        self.balance_rows: dict = {}
        self.bonus_rows: dict = {}
        self.balance = 0
        self.bonus = 0
        self.n = 0
        self.topups: dict[str, TopupPayment] = {}
        self.events: dict[tuple[str, str], RefundEvent] = {}
        self.paid_quotes: dict[str, int] = {}
        self.then_paid: dict[str, int] = {}
        self.orders: dict[str, BalancePayment] = {}
        self.refund_refs: dict[str, set[str]] = {}
        self.invoices: dict[str, tuple[str, BonusEntry]] = {}
        self.late_spent = False

    def _id(self, prefix):
        self.n += 1
        return f"{prefix}{self.n}"

    def _write(self, rows):
        """`ON CONFLICT DO NOTHING`: balances change only by the rows actually inserted."""
        rows = [r for r in rows if r is not None]
        fresh_balance = unrecorded(
            [r for r in rows if isinstance(r, BalanceEntry)], self.balance_rows
        )
        fresh_bonus = unrecorded([r for r in rows if isinstance(r, BonusEntry)], self.bonus_rows)
        for row in fresh_balance:
            self.balance_rows[row.key] = row
            self.balance += row.amount_kop
        for row in fresh_bonus:
            self.bonus_rows[row.key] = row
            self.bonus += row.amount_kop
            self.late_spent |= row.kind == "spend_late"
        return fresh_balance + fresh_bonus

    def _pick(self, data, items):
        return data.draw(st.sampled_from(sorted(items)))

    # bonuses from outside (referral accruals are row 1.7b): plain journal rows here
    @rule(amount=amounts)
    def bonus_accrual(self, amount):
        self._write([BonusEntry("c1", "referral", amount, self._id("ref"), level=1)])

    @rule(amount=amounts)
    def open_invoice_with_bonuses(self, amount):
        payment = self._id("inv")
        try:
            spend = reserve("c1", payment, self.bonus, amount)
        except Stale:
            assert self.bonus < amount
            return
        assert spend is not None
        self._write([spend])
        self.invoices[payment] = ("pending", spend)

    @precondition(lambda self: self.invoices)
    @rule(data=st.data(), new=st.sampled_from(["succeeded", "cancelled", "failed"]))
    def invoice_moves(self, data, new):
        payment = self._pick(data, self.invoices)
        status, spend = self.invoices[payment]
        if new == "succeeded" and status not in ("pending", "cancelled", "failed"):
            return
        if new != "succeeded" and status != "pending":
            return
        rows = on_transition(status, new, spend)
        self._write(rows)
        assert self._write(rows) == ()  # the repeated event inserts nothing
        self.invoices[payment] = (new, spend)

    @rule(
        amount=amounts,
        then_pay=st.none() | st.tuples(amounts, st.integers(0, 5_000)),
    )
    def open_topup(self, amount, then_pay):
        plan = plan_topup(_req(max(amount, MIN)), balance_enabled=True, min_payment_kop=MIN)
        snapshot = None
        if then_pay is not None:
            snapshot = ThenPaySnapshot(self._id("q"), then_pay[0], then_pay[1])
            for old in superseded_then_pay(self.topups.values()):
                self.topups[old] = replace(self.topups[old], status="cancelled")
        topup = TopupPayment(self._id("t"), "c1", "pending", plan.credit_kop, snapshot)
        self.topups[topup.id] = topup

    @precondition(lambda self: self.topups)
    @rule(data=st.data(), matches=st.booleans(), available=st.booleans())
    def confirm_topup(self, data, matches, available):
        topup = self.topups[self._pick(data, self.topups)]
        if topup.status == "refunded":
            return
        snap = topup.then_pay
        requote = None
        if snap is not None:
            requote = Requote(snap.total_kop + (0 if matches else 1), snap.bonus_kop)
        before = self.balance
        settled = settle_topup(
            topup,
            balance_kop=self.balance,
            bonus_balance_kop=self.bonus,
            requote=requote,
            order_available=available,
        )
        written = self._write(settled.entries)
        # the topup is succeeded in the same transaction, before its then_pay charge
        self.topups[topup.id] = replace(topup, status="succeeded")
        if topup.status in ("pending", "cancelled", "failed"):
            assert self.balance == before + topup.credit_kop
        else:
            assert written == () and settled.then_pay is None
        decision = settled.then_pay
        if isinstance(decision, ThenPay):
            assert topup.status == "pending", "then_pay never runs on a late success"
            assert matches and available
            self.then_paid[topup.id] = self.then_paid.get(topup.id, 0) + 1
            order_id = decision.request_key  # UNIQUE (request_key): one payment per topup
            assert order_id not in self.orders
            charge = charge_order(
                customer_id="c1",
                payment_id=order_id,
                balance_kop=self.balance,
                bonus_balance_kop=self.bonus,
                total_kop=decision.total_kop,
                bonus_kop=decision.bonus_kop,
                bonus_cap=100,
                pending_topups=self.topups.values(),
                paying_topup_id=topup.id,
            )
            self._write([charge.entry, charge.bonus])
            self._cancel(charge.cancel_topups)
            self._paid(decision.quote_id)
            self.orders[order_id] = BalancePayment(order_id, "c1", decision.total_kop, "succeeded")
            self.refund_refs[order_id] = set()
        elif snap is not None and topup.status in ("pending", "cancelled", "failed"):
            assert isinstance(decision, KeepOnBalance)
        # the same confirmation again: nothing written, then_pay not run
        again = settle_topup(
            self.topups[topup.id],
            balance_kop=self.balance,
            bonus_balance_kop=self.bonus,
            requote=requote,
            order_available=available,
        )
        assert again.entries == () and again.then_pay is None

    @precondition(lambda self: any(t.status == "pending" for t in self.topups.values()))
    @rule(data=st.data(), new=st.sampled_from(["cancelled", "failed"]))
    def drop_topup(self, data, new):
        pending = [k for k, t in self.topups.items() if t.status == "pending"]
        topup_id = self._pick(data, pending)
        self.topups[topup_id] = replace(self.topups[topup_id], status=new)

    def _cancel(self, topup_ids):
        for topup_id in topup_ids:
            assert self.topups[topup_id].status == "pending"
            self.topups[topup_id] = replace(self.topups[topup_id], status="cancelled")

    def _paid(self, quote_id):
        self.paid_quotes[quote_id] = self.paid_quotes.get(quote_id, 0) + 1

    @precondition(
        lambda self: any(t.status == "pending" and t.then_pay for t in self.topups.values())
    )
    @rule(data=st.data())
    def pay_the_awaited_order_directly(self, data):
        """The order of a pending «top up and pay» paid from the balance another way."""
        waiting = [k for k, t in self.topups.items() if t.status == "pending" and t.then_pay]
        snap = self.topups[self._pick(data, waiting)].then_pay
        self.pay_order(snap.total_kop, snap.bonus_kop, quote_id=snap.quote_id)

    @rule(total=amounts, bonus=st.integers(0, 5_000))
    def pay_order(self, total, bonus, quote_id=None):
        bonus = min(bonus, max(0, self.bonus))
        payment = self._id("o")
        try:
            charge = charge_order(
                customer_id="c1",
                payment_id=payment,
                balance_kop=self.balance,
                bonus_balance_kop=self.bonus,
                total_kop=total,
                bonus_kop=bonus,
                bonus_cap=100,
                pending_topups=self.topups.values(),
                paying_topup_id=None,
            )
        except InsufficientFunds as error:
            assert error.shortfall_kop == total - self.balance > 0
            return
        before = self.balance
        self._write([charge.entry, charge.bonus])
        assert self.balance == before - total
        self._cancel(charge.cancel_topups)
        self._paid(quote_id or payment)
        self.orders[payment] = BalancePayment(payment, "c1", total, "succeeded")
        self.refund_refs[payment] = set()

    @precondition(lambda self: self.orders)
    @rule(data=st.data(), amount=amounts, reuse=st.booleans(), edge=st.integers(-1, 1) | st.none())
    def refund_order(self, data, amount, reuse, edge):
        order = self.orders[self._pick(data, self.orders)]
        if edge is not None:  # boundary: what is left to refund -1..+1
            amount = order.amount_kop - order.refunded_kop + edge
            if amount <= 0:
                return
        refs = self.refund_refs[order.id]
        ref = self._pick(data, refs) if reuse and refs else self._id("rf")
        try:
            refund = balance_refund(order, amount, ref, recorded_refs=refs)
        except InvalidInput:
            assert amount > order.amount_kop - order.refunded_kop
            return
        except Conflict:
            assert order.status != "succeeded"
            return
        if ref in refs:
            assert refund.entry is None
            return
        assert refund.refunded_kop == order.refunded_kop + amount <= order.amount_kop
        inserted = self._write([refund.entry])
        assert len(inserted) == 1
        refs.add(ref)
        self.orders[order.id] = replace(
            order, refunded_kop=refund.refunded_kop, status=refund.status
        )

    @precondition(
        lambda self: any(
            t.status in ("succeeded", "refunded", "charged_back") for t in self.topups.values()
        )
    )
    @rule(data=st.data(), amount=amounts, dispute=st.booleans(), reuse=st.booleans())
    def reverse_topup(self, data, amount, dispute, reuse):
        paid = [
            k
            for k, t in self.topups.items()
            if t.status in ("succeeded", "refunded", "charged_back")
        ]
        topup = self.topups[self._pick(data, paid)]
        refs = {ref for payment_id, ref in self.events if payment_id == topup.id}
        provider_refs = sorted(r for r in refs if not r.endswith(":won"))
        ref = self._pick(data, provider_refs) if reuse and provider_refs else self._id("x")
        kind = "dispute" if dispute else "refund"
        if reuse and ref in refs and self.events[(topup.id, ref)].kind != kind:
            return  # the provider never reuses an id across kinds
        reversed_before = self._net_reversed(topup.id)
        before = self.balance
        rev = topup_reversal(
            topup,
            amount,
            ref,
            kind=kind,
            balance_kop=self.balance,
            reversed_before_kop=reversed_before,
            recorded_refs=refs,
        )
        if kind == "dispute" and f"{ref}:won" in refs:
            assert rev == ManualReview(topup.id, ref, "dispute_after_win")
            assert self.balance == before
            return
        assert isinstance(rev, Reversal)
        if ref in refs:
            assert rev.entry is None and rev.event is None
            assert rev.balance_shortfall_kop == topup.balance_shortfall_kop
            return
        assert rev.event == RefundEvent(
            topup.id, ref, kind, amount, rev.reversed_kop, rev.shortfall_kop
        )
        assert rev.reversed_kop + rev.shortfall_kop + rev.ignored_kop == amount
        assert rev.reversed_kop <= before
        self._write([rev.entry])
        assert self.balance == before - rev.reversed_kop
        self.events[rev.event.key] = rev.event
        status = "charged_back" if dispute else topup.status
        if not dispute and topup.status == "succeeded":
            status = "refunded"
        self.topups[topup.id] = replace(
            topup, status=status, balance_shortfall_kop=rev.balance_shortfall_kop
        )

    def _net_reversed(self, topup_id):
        """Reversal rows minus dispute_won rows of a topup, as a positive sum."""
        return -sum(
            r.amount_kop
            for r in self.balance_rows.values()
            if r.kind in ("reversal", "dispute_won") and r.payment_id == topup_id
        )

    @precondition(lambda self: any(t.status == "charged_back" for t in self.topups.values()))
    @rule(data=st.data())
    def win_dispute(self, data):
        disputed = [k for k, t in self.topups.items() if t.status == "charged_back"]
        topup = self.topups[self._pick(data, disputed)]
        refs = {ref for payment_id, ref in self.events if payment_id == topup.id}
        disputes = sorted(
            ref for (pid, ref), e in self.events.items() if pid == topup.id and e.kind == "dispute"
        )
        ref = data.draw(st.none() | st.sampled_from(disputes)) if disputes else None
        dispute = self.events[(topup.id, ref)] if ref else None
        before, shortfall_before = self.balance, topup.balance_shortfall_kop
        won = dispute_won(topup, dispute, recorded_refs=refs)
        if dispute is None or won_ref(dispute.ref) in refs:
            assert won.entry is None and won.event is None
            assert won.balance_shortfall_kop == shortfall_before
            return
        self._write([won.entry])
        assert self.balance == before + dispute.reversed_kop
        assert won.balance_shortfall_kop == shortfall_before - dispute.shortfall_kop
        self.events[won.event.key] = won.event
        topup = replace(topup, status="succeeded", balance_shortfall_kop=won.balance_shortfall_kop)
        self.topups[topup.id] = topup
        again = dispute_won(topup, dispute, recorded_refs=refs | {won.event.ref})
        assert again.entry is None and again.event is None
        assert again.balance_shortfall_kop == topup.balance_shortfall_kop

    @rule(offset=st.integers(-2, 2))
    def adjust_near_zero(self, offset):
        """Boundary: an adjustment that leaves the balance at -2..2."""
        delta = offset - self.balance
        if delta:
            self.adjust(delta)

    @rule(offset=st.integers(-2, 2), bonus=st.integers(0, 5_000))
    def pay_near_the_balance(self, offset, bonus):
        """Boundary: an order that costs the balance -2..+2."""
        if self.balance + offset > 0:
            self.pay_order(self.balance + offset, bonus)

    @rule(delta=st.integers(-50_000, 50_000).filter(bool), system=st.booleans())
    def adjust(self, delta, system=False):
        try:
            entry = owner_adjustment(
                customer_id="c1",
                balance_kop=self.balance,
                delta_kop=delta,
                comment="owner fix",
                actor_id=None if system else "owner",
                ref=self._id("adj"),
            )
        except InsufficientFunds:
            assert self.balance + delta < 0
            return
        self._write([entry])

    @invariant()
    def balance_is_its_journal_and_never_negative(self):
        assert self.balance == balance_of(self.balance_rows.values()) >= 0

    @invariant()
    def bonus_is_its_journal(self):
        assert self.bonus == bonus_balance(self.bonus_rows.values())
        if not self.late_spent:
            assert self.bonus >= 0

    @invariant()
    def bonus_reserve_round_trips(self):
        for payment, (status, spend) in self.invoices.items():
            net = sum(r.amount_kop for r in self.bonus_rows.values() if r.payment_id == payment)
            assert net == (0 if status in ("cancelled", "failed") else spend.amount_kop)

    @invariant()
    def refunds_stay_within_the_payment(self):
        for order in self.orders.values():
            refunded = sum(
                r.amount_kop
                for r in self.balance_rows.values()
                if r.kind == "refund" and r.payment_id == order.id
            )
            assert refunded == order.refunded_kop <= order.amount_kop
            assert (order.status == "refunded") == (order.refunded_kop == order.amount_kop)

    @invariant()
    def then_pay_at_most_once_and_reversals_within_the_topup(self):
        assert all(count == 1 for count in self.then_paid.values())
        assert all(count == 1 for count in self.paid_quotes.values()), "an order paid twice"
        for topup in self.topups.values():
            reversed_kop = self._net_reversed(topup.id)
            assert (
                0 <= reversed_kop and reversed_kop + topup.balance_shortfall_kop <= topup.credit_kop
            )
            events = [e for (payment_id, _), e in self.events.items() if payment_id == topup.id]
            assert all(e.reversed_kop >= 0 and e.shortfall_kop >= 0 for e in events)
            assert sum(e.sign * e.reversed_kop for e in events) == reversed_kop
            assert sum(e.sign * e.shortfall_kop for e in events) == topup.balance_shortfall_kop


# Twice the examples of the profile (tests/levels.py): 200 in `ci`, more in `money`.
BalanceMachine.TestCase.settings = settings(
    max_examples=2 * settings.default.max_examples, stateful_step_count=40, deadline=None
)
TestBalanceMachine = BalanceMachine.TestCase
