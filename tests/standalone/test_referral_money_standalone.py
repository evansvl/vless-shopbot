"""P5 of row 3.11 on standalone Postgres, where the referral balance is a column (spec 4.14).

Generated sequences of credit, request, cancel, the owner's decision, the withdrawal switch and
minimum changes. After every step the referral journal adds up to `referral_balance_kop`, the
balance is what the steps say it is (no hold above it, never below zero), and the customer
never has two requests in work. One shop for every example, a new customer in each: a fresh
database per example would make the run far longer. Examples follow the level's profile.
"""

from __future__ import annotations

import asyncio
import itertools

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select

from vless_shopbot_core.errors import Conflict, InvalidInput, Stale
from vless_shopbot_core.testing.contracts._support import customer, withdraw
from vless_shopbot_infrastructure.db import WithdrawalRequest

from .test_referral_races import CARD, referral

pytestmark = pytest.mark.money

money = st.integers(min_value=1, max_value=60_000)
steps = st.lists(
    st.one_of(
        st.tuples(st.just("credit"), money),
        st.tuples(st.just("request"), money),
        st.tuples(st.just("cancel"), st.just(0)),
        st.tuples(st.just("paid"), st.just(0)),
        st.tuples(st.just("reject"), st.just(0)),
        st.tuples(st.just("switch"), st.integers(0, 1)),
        st.tuples(st.just("minimum"), st.integers(min_value=1, max_value=30_000)),
    ),
    min_size=1,
    max_size=12,
)
_keys = itertools.count()


def pending_rows(raw, customer_id: str) -> int:
    with raw.db.transaction() as session:
        return session.scalar(
            select(func.count())
            .select_from(WithdrawalRequest)
            .where(WithdrawalRequest.account_id == int(customer_id))
            .where(WithdrawalRequest.status == "pending")
        )


@settings(deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(sequence=steps)
def test_the_referral_balance_follows_every_withdrawal_step(standalone_harness, sequence):
    asyncio.run(_run(standalone_harness, sequence))


async def _run(h, sequence) -> None:
    s = getattr(h, "p5_shop", None)  # one shop per harness, made by the first example
    if s is None:
        s = h.p5_shop = await h.new_shop()
    raw = h.shop(s)
    b = h.backends(s)
    await h.store_raw_setting(s, "referrals.withdrawal.enabled", True)
    await h.store_raw_setting(s, "referrals.withdrawal.methods", "card")
    await h.store_raw_setting(s, "referrals.withdrawal.min_kop.card", 1)
    c = await customer(h, s)
    await b.referrals.save_payout_details(s, c.id, "card", CARD)
    expected, pending, minimum = 0, None, 1
    for step, value in sequence:
        if step == "credit":
            await h.credit_referral(s, c.id, value)
            expected += value
        elif step == "request":
            try:
                made = await withdraw(b.referrals, s, c.id, "card", value, f"tg:p5:{next(_keys)}")
            except (Conflict, InvalidInput):
                assert pending is not None or value > expected or value < minimum
            else:
                assert pending is None and minimum <= value <= expected
                pending, expected = made, expected - value
        elif step == "cancel" and pending is not None:
            await b.referrals.cancel_withdrawal(s, c.id, pending.id, f"tg:p5:{next(_keys)}")
            pending, expected = None, expected + pending.amount_kop
        elif step in ("paid", "reject") and pending is not None:
            await h.decide_withdrawal(s, pending.id, step, "Пример")
            if step == "reject":
                expected += pending.amount_kop
            pending = None
        elif step in ("cancel", "paid", "reject"):
            last = await b.referrals.withdrawal(s, c.id)
            if last is not None:
                with pytest.raises(Stale):
                    await b.referrals.cancel_withdrawal(s, c.id, last.id, f"tg:p5:{next(_keys)}")
        elif step == "switch":
            await h.store_raw_setting(s, "referrals.withdrawal.enabled", bool(value))
        elif step == "minimum":
            await h.store_raw_setting(s, "referrals.withdrawal.min_kop.card", value)
            minimum = value
        assert referral(raw, c.id) == expected >= 0
        assert pending_rows(raw, c.id) == (0 if pending is None else 1)
