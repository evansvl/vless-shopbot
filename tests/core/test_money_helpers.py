"""Small money helpers used by the port implementations (spec 4.5, 4.13, 4.14)."""

import math
from decimal import Decimal
from fractions import Fraction

import pytest
from hypothesis import given
from hypothesis import strategies as st

from vless_shopbot_core.money.balance import (
    RefundEvent,
    refund_status,
    refund_totals,
    stars_for_kop,
)
from vless_shopbot_core.money.referrals import discounted_kop

amounts = st.integers(min_value=1, max_value=10_000_000)
percents = st.decimals(min_value=0, max_value=99, places=2, allow_nan=False)
rates = st.decimals(min_value=Decimal("0.01"), max_value=10_000, places=2, allow_nan=False)


def half_up(value: Fraction) -> int:
    return math.floor(value + Fraction(1, 2))


@given(amounts, percents)
def test_discounted_total_rounds_half_up_once(amount, percent):
    total = discounted_kop(amount, percent)
    assert total == half_up(Fraction(amount) * (100 - Fraction(percent)) / 100)
    assert 0 <= total <= amount


@given(st.integers(1, 100_000), rates, percents)
def test_an_unrounded_stars_price_is_rounded_only_at_the_end(stars, rate, percent):
    exact = Fraction(stars) * Fraction(rate) * 100
    total = discounted_kop(Decimal(stars) * rate * 100, percent)
    assert total == half_up(exact * (100 - Fraction(percent)) / 100)


def test_half_a_kopeck_rounds_up():
    assert discounted_kop(Decimal("100.5"), Decimal(0)) == 101
    assert discounted_kop(19_900, Decimal(5)) == 18_905
    assert discounted_kop(19_910, Decimal("2.5")) == 19_412  # 19 412.25
    assert discounted_kop(30, Decimal(5)) == 29  # 28.5 rounds up
    with pytest.raises(ValueError):
        discounted_kop(-1, Decimal(5))


@given(amounts, rates)
def test_stars_cover_the_amount_with_the_fewest_stars(amount, rate):
    stars = stars_for_kop(amount, rate)
    price = Fraction(rate) * 100
    assert stars >= 1 and stars * price >= amount
    assert stars == 1 or (stars - 1) * price < amount


def test_stars_need_a_positive_amount():
    with pytest.raises(ValueError):
        stars_for_kop(0, Decimal("1.5"))


def event(ref, kind, amount, reversed_kop=0, shortfall=0, payment="pay-1"):
    return RefundEvent(payment, ref, kind, amount, reversed_kop, shortfall)


def test_refund_totals_net_out_won_disputes():
    events = [
        event("re_1", "refund", 3_000, 3_000),
        event("dp_1", "dispute", 7_000, 5_000, 2_000),
        event("dp_1:won", "dispute_won", 7_000, 5_000, 2_000),
        event("re_2", "refund", 1_000, 1_000),
        event("re_x", "refund", 9_000, 9_000, payment="pay-2"),
    ]
    totals = refund_totals(events, "pay-1")
    assert totals.reversed_net_kop == 3_000 + 5_000 - 5_000 + 1_000
    assert totals.refunded == 3_000 + 1_000


@given(st.lists(st.tuples(st.integers(1, 5_000), st.integers(0, 5_000)), max_size=6))
def test_refund_totals_add_up_refunds(rows):
    events = [
        event(f"re_{i}", "refund", amount, min(amount, taken))
        for i, (amount, taken) in enumerate(rows)
    ]
    totals = refund_totals(events, "pay-1")
    assert totals.refunded == sum(e.amount_kop for e in events)
    assert totals.reversed_net_kop == sum(e.reversed_kop for e in events)


@given(st.integers(0, 20_000), st.integers(1, 20_000))
def test_refund_status_follows_the_lifecycle(refunded, amount):
    status = refund_status("succeeded", "refund", refunded=refunded, payment_amount=amount)
    assert status == ("refunded" if refunded >= amount else "succeeded")
    for prev in ("succeeded", "refunded"):
        assert (
            refund_status(prev, "dispute", refunded=refunded, payment_amount=amount)
            == "charged_back"
        )
    assert refund_status("charged_back", "refund", refunded=refunded, payment_amount=amount) == (
        "charged_back"
    )


@given(
    st.lists(
        st.tuples(st.sampled_from(["refund", "dispute"]), st.integers(1, 5_000), st.booleans()),
        max_size=6,
    )
)
def test_refund_totals_leave_out_won_disputes(rows):
    events = []
    for i, (kind, amount, won) in enumerate(rows):
        ref = f"{kind}_{i}"
        events.append(event(ref, kind, amount, amount))
        if kind == "dispute" and won:
            events.append(event(f"{ref}:won", "dispute_won", amount, amount))
    totals = refund_totals(events, "pay-1")
    open_rows = [(k, a) for k, a, w in rows if not (k == "dispute" and w)]
    assert totals.refunded == sum(a for _, a in open_rows)
    assert totals.reversed_net_kop == sum(a for _, a in open_rows)
