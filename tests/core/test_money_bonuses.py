"""Bonus spending on orders (spec 4.5, 3.3 bonus_ledger): examples per rule plus properties."""

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from vless_shopbot_core.errors import Stale
from vless_shopbot_core.money.bonuses import (
    PAYMENT_TRANSITIONS,
    BonusEntry,
    bonus_balance,
    bonus_cap_kop,
    check_transition,
    on_transition,
    release,
    reserve,
    spend_late,
    split_bonus,
)

MIN = 100  # min_payment_kop default (spec 3.7)
STATUSES = ("pending", "succeeded", "cancelled", "failed", "refunded", "charged_back")


# Rows


def test_entry_sign_and_level_follow_the_kind():
    assert BonusEntry("c", "spend", -10, "p").key == ("p", "spend", "c", None, None)
    assert BonusEntry("c", "referral", 10, "p", level=2).key == ("p", "referral", "c", 2, None)
    restore = BonusEntry("c", "referral_restore", 10, "p", level=1, ref="d1")
    assert restore.key == ("p", "referral_restore", "c", 1, "d1")
    for bad in (
        dict(kind="spend", amount_kop=10),
        dict(kind="spend_release", amount_kop=-10),
        dict(kind="spend_late", amount_kop=10),
        dict(kind="spend", amount_kop=0),
        dict(kind="referral", amount_kop=10),  # no level
        dict(kind="referral", amount_kop=10, level=4),
        dict(kind="spend", amount_kop=-10, level=1),
        dict(kind="referral_restore", amount_kop=-10, level=1),  # restore is positive
        dict(kind="referral_restore", amount_kop=10),  # restore is levelled
    ):
        with pytest.raises(ValueError):
            BonusEntry("c", payment_id="p", **bad)


def test_partial_reversals_of_one_slot_have_different_keys():
    """UNIQUE (payment_id, kind, bot_user_id, level, ref): ref tells two partial refunds apart."""
    first = BonusEntry("c", "referral_reversal", -40, "p", level=1, ref="refund-1")
    second = BonusEntry("c", "referral_reversal", -60, "p", level=1, ref="refund-2")
    repeat = BonusEntry("c", "referral_reversal", -40, "p", level=1, ref="refund-1")
    assert first.key != second.key and first.key == repeat.key
    rows = {}
    for row in (first, second, repeat):
        rows.setdefault(row.key, row)
    assert bonus_balance(rows.values()) == -100


def test_amount_must_be_an_int():
    with pytest.raises(ValueError):
        BonusEntry("c", "spend", Decimal(-10), "p")  # type: ignore[arg-type]


# bonus_cap


def test_bonus_cap_is_a_percent_of_the_sum_after_discounts_rounded_down():
    assert bonus_cap_kop(10_000, 100) == 10_000
    assert bonus_cap_kop(10_000, 50) == 5_000
    assert bonus_cap_kop(999, Decimal("33.3")) == 332  # 332.667 down
    assert bonus_cap_kop(10_000, 0) == 0
    with pytest.raises(ValueError):
        bonus_cap_kop(10_000, 101)


# split_bonus: spec 4.5 bullets


def test_balance_method_has_no_minimum_and_no_zeroing():
    split = split_bonus(
        50, 0, 100, use_bonus=False, method="balance", kind="purchase", min_payment_kop=MIN
    )
    assert (split.bonus_kop, split.payable_kop, split.method) == (0, 50, "balance")
    split = split_bonus(
        10_000, 9_950, 100, use_bonus=True, method="balance", kind="renewal", min_payment_kop=MIN
    )
    assert (split.bonus_kop, split.payable_kop, split.method) == (9_950, 50, "balance")


def test_bonus_cap_limits_bonuses_on_a_balance_payment():
    split = split_bonus(
        10_000, 50_000, 30, use_bonus=True, method="balance", kind="purchase", min_payment_kop=MIN
    )
    assert (split.bonus_kop, split.payable_kop) == (3_000, 7_000)


def test_merchant_takes_fewer_bonuses_to_keep_the_minimum():
    split = split_bonus(
        10_000, 9_950, 100, use_bonus=True, method="merchant", kind="purchase", min_payment_kop=MIN
    )
    assert (split.bonus_kop, split.payable_kop, split.method) == (9_900, 100, "merchant")


def test_bonuses_covering_the_whole_order_make_a_bonus_payment():
    for method in ("merchant", "stars", "balance"):
        split = split_bonus(
            10_000, 10_000, 100, use_bonus=True, method=method, kind="renewal", min_payment_kop=MIN
        )
        assert (split.bonus_kop, split.payable_kop, split.method) == (10_000, 0, "bonus")


def test_merchant_purchase_below_the_minimum_counts_as_zero():
    split = split_bonus(
        99, 500, 100, use_bonus=True, method="merchant", kind="purchase", min_payment_kop=MIN
    )
    assert (split.bonus_kop, split.payable_kop, split.method) == (0, 0, "bonus")


@pytest.mark.parametrize(
    "total, expected",
    [(MIN - 1, (0, 0, "bonus")), (MIN, (0, MIN, "merchant")), (MIN + 1, (0, MIN + 1, "merchant"))],
)
def test_merchant_purchase_at_the_minimum_edge(total, expected):
    split = split_bonus(
        total, 0, 100, use_bonus=True, method="merchant", kind="purchase", min_payment_kop=MIN
    )
    assert (split.bonus_kop, split.payable_kop, split.method) == expected


@pytest.mark.parametrize(
    "balance, expected",
    [
        (10_000 - MIN - 1, (10_000 - MIN - 1, MIN + 1)),
        (10_000 - MIN, (10_000 - MIN, MIN)),
        (10_000 - MIN + 1, (10_000 - MIN, MIN)),  # one kopeck of bonuses fewer
    ],
)
def test_merchant_bonuses_at_the_minimum_edge(balance, expected):
    split = split_bonus(
        10_000, balance, 100, use_bonus=True, method="merchant", kind="renewal", min_payment_kop=MIN
    )
    assert (split.bonus_kop, split.payable_kop) == expected and split.method == "merchant"


def test_upgrade_and_devices_below_the_minimum_belong_to_pricing():
    for kind in ("upgrade", "devices"):
        with pytest.raises(ValueError):
            split_bonus(
                99, 0, 100, use_bonus=False, method="merchant", kind=kind, min_payment_kop=MIN
            )


def test_stars_have_no_minimum():
    split = split_bonus(
        10_000, 9_990, 100, use_bonus=True, method="stars", kind="purchase", min_payment_kop=MIN
    )
    assert (split.bonus_kop, split.payable_kop, split.method) == (9_990, 10, "stars")


def test_negative_bonus_balance_pays_nothing():
    split = split_bonus(
        10_000, -1, 100, use_bonus=True, method="balance", kind="purchase", min_payment_kop=MIN
    )
    assert split.bonus_kop == 0


def test_no_bonuses_without_use_bonus_and_never_on_a_topup():
    split = split_bonus(
        10_000, 5_000, 100, use_bonus=False, method="balance", kind="purchase", min_payment_kop=MIN
    )
    assert split.bonus_kop == 0
    with pytest.raises(ValueError):
        split_bonus(
            10_000, 5_000, 100, use_bonus=True, method="merchant", kind="topup", min_payment_kop=MIN
        )


@given(
    total=st.integers(0, 10**7),
    free_balance=st.integers(-(10**6), 10**7),
    edge=st.none() | st.integers(-1, 1),
    total_edge=st.none() | st.integers(-1, 1),
    cap=st.integers(0, 100),
    use=st.booleans(),
    method=st.sampled_from(["merchant", "stars", "balance"]),
    kind=st.sampled_from(["purchase", "renewal"]),
    minimum=st.integers(1, 10_000),
)
def test_split_properties(total, free_balance, edge, total_edge, cap, use, method, kind, minimum):
    if total_edge is not None:  # boundary: the total at the minimum -1..+1
        total = max(0, minimum + total_edge)
    # boundary: bonuses that leave exactly the minimum -1..+1 to pay
    balance = free_balance if edge is None else total - minimum + edge
    split = split_bonus(
        total, balance, cap, use_bonus=use, method=method, kind=kind, min_payment_kop=minimum
    )
    assert 0 <= split.bonus_kop <= max(0, balance) and split.payable_kop >= 0
    assert split.bonus_kop <= bonus_cap_kop(total, cap)
    if not use:
        assert split.bonus_kop == 0
    assert (split.method == "bonus") == (split.payable_kop == 0)
    zeroed = method == "merchant" and 0 < total < minimum
    if zeroed:
        assert (split.bonus_kop, split.payable_kop) == (0, 0)
    else:
        assert split.bonus_kop + split.payable_kop == total
    if method == "merchant" and split.payable_kop:
        assert split.payable_kop >= minimum


# Reserve, release, late spend


def test_reserve_writes_spend_only_when_the_balance_covers_it():
    assert reserve("c", "p", 500, 0) is None
    entry = reserve("c", "p", 500, 500)
    assert entry == BonusEntry("c", "spend", -500, "p")
    with pytest.raises(Stale):
        reserve("c", "p", 499, 500)
    with pytest.raises(Stale):
        reserve("c", "p", -1, 1)


def test_release_and_late_spend_go_to_whoever_spent():
    spend = BonusEntry("spender", "spend", -300, "p")
    assert release(spend) == BonusEntry("spender", "spend_release", 300, "p")
    assert spend_late(spend) == BonusEntry("spender", "spend_late", -300, "p")
    with pytest.raises(ValueError):
        release(release(spend))


def test_cancel_releases_and_late_success_spends_again():
    spend = BonusEntry("c", "spend", -300, "p")
    assert on_transition("pending", "cancelled", spend) == (release(spend),)
    assert on_transition("pending", "failed", spend) == (release(spend),)
    assert on_transition("cancelled", "succeeded", spend) == (spend_late(spend),)
    assert on_transition("failed", "succeeded", spend) == (spend_late(spend),)


def test_success_refund_and_dispute_never_touch_bonuses():
    spend = BonusEntry("c", "spend", -300, "p")
    for prev, new in (
        ("pending", "succeeded"),
        ("succeeded", "refunded"),
        ("succeeded", "charged_back"),
        ("refunded", "charged_back"),
        ("charged_back", "succeeded"),
    ):
        assert on_transition(prev, new, spend) == ()
    assert on_transition("pending", "cancelled", None) == ()


def test_lifecycle_rejects_transitions_spec_does_not_have():
    for prev in STATUSES:
        for new in STATUSES:
            if (prev, new) in PAYMENT_TRANSITIONS:
                check_transition(prev, new)
            else:
                with pytest.raises(ValueError):
                    check_transition(prev, new)


def test_late_spend_may_drive_the_balance_negative():
    spend = BonusEntry("c", "spend", -300, "p")
    rows = [BonusEntry("c", "referral", 300, "r", level=1), spend, release(spend)]
    other = reserve("c", "q", bonus_balance(rows), 300)
    assert other is not None
    rows += [other, spend_late(spend)]
    assert bonus_balance(rows) == -300
    with pytest.raises(Stale):
        reserve("c", "z", bonus_balance(rows), 1)


paths = st.sampled_from(
    [
        ("succeeded",),
        ("cancelled",),
        ("failed",),
        ("cancelled", "succeeded"),
        ("failed", "succeeded"),
        ("succeeded", "refunded", "charged_back", "succeeded"),
        ("cancelled", "succeeded", "charged_back"),
    ]
)


@given(amount=st.integers(1, 10**6), path=paths, repeats=st.integers(1, 3))
def test_spend_release_round_trip(amount, path, repeats):
    """Per payment: cancelled or failed nets 0, any paid end nets the reserve, repeats add nothing."""
    spend = BonusEntry("c", "spend", -amount, "p")
    rows = {spend.key: spend}
    status = "pending"
    for new in path:
        for _ in range(repeats):  # a repeated event yields the same keys
            for row in on_transition(status, new, spend):
                rows.setdefault(row.key, row)
        status = new
    total = bonus_balance(rows.values())
    assert total == (0 if status in ("cancelled", "failed") else -amount)
