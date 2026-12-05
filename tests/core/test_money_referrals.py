"""Money rules of the referral program and withdrawal (spec 4.14, 4.5, 3.3); fake data only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    initialize,
    invariant,
    multiple,
    rule,
)

from vless_shopbot_core.errors import Conflict, InsufficientFunds, InvalidInput, Stale
from vless_shopbot_core.money.referrals import (
    ANNULMENT_REF,
    JournalEntry,
    ManualReview,
    RewardSource,
    accrue,
    active_levels,
    annul,
    decide_withdrawal,
    dispute_ref,
    earned_by_level,
    fresh,
    is_external,
    is_first_purchase,
    level_reward_kop,
    referral_balance,
    referral_chain,
    restore_after_dispute,
    reverse,
    welcome_percent,
    withdrawal_flags,
    withdrawal_hold,
)
from vless_shopbot_core.settings import ReferralSettings, WithdrawalSettings
from vless_shopbot_core.settings.schema import WithdrawalMinimums

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
LEVELS = [Decimal(10), Decimal(3), Decimal(1)]
WITHDRAWAL = WithdrawalSettings(
    enabled=True,
    methods=["sbp", "card"],
    min_kop=WithdrawalMinimums(sbp=5_000, card=10_000, usdt_trc20=50_000, ton=50_000),
)


def _hold(**overrides):
    args = dict(
        customer_id="u1",
        withdrawal_id="w1",
        method="card",
        amount_kop=20_000,
        balance_kop=50_000,
        settings=WITHDRAWAL,
        has_details=True,
        has_pending=False,
        details_updated_at=NOW,
        details_seen=NOW,
    )
    args.update(overrides)
    return withdrawal_hold(**args)


def _decide(status, action, reason=None, decided_reason=None):
    return decide_withdrawal(
        status,
        action,
        customer_id="u1",
        withdrawal_id="w1",
        amount_kop=20_000,
        reason=reason,
        decided_reason=decided_reason,
    )


# Accrual: levels up the chain, journal by the withdrawal setting (spec 4.14)


def test_accrual_pays_every_level_up_the_chain_to_bonuses():
    entries = accrue(
        payment_id="p1",
        amount_kop=100_000,
        chain=["a", "b", "c"],
        levels=LEVELS,
        withdrawal_enabled=False,
    )
    assert [(e.journal, e.kind, e.customer_id, e.level, e.amount_kop) for e in entries] == [
        ("bonus", "referral", "a", 1, 10_000),
        ("bonus", "referral", "b", 2, 3_000),
        ("bonus", "referral", "c", 3, 1_000),
    ]
    assert all(e.payment_id == "p1" for e in entries)


def test_accrual_with_withdrawal_on_goes_to_the_referral_balance():
    entries = accrue(
        payment_id="p1", amount_kop=100_000, chain=["a"], levels=LEVELS, withdrawal_enabled=True
    )
    assert [(e.journal, e.kind, e.amount_kop) for e in entries] == [("referral", "reward", 10_000)]
    assert referral_balance(entries, "a") == 10_000


def test_levels_beyond_the_chain_and_zero_rewards_write_nothing():
    assert (
        accrue(payment_id="p", amount_kop=100_000, chain=[], levels=LEVELS, withdrawal_enabled=True)
        == ()
    )
    entries = accrue(
        payment_id="p",
        amount_kop=5,
        chain=["a", "b"],
        levels=[Decimal(50), Decimal(10)],
        withdrawal_enabled=True,
    )
    assert [(e.customer_id, e.amount_kop) for e in entries] == [("a", 2)]


@pytest.mark.parametrize(
    ("amount", "percent", "reward"),
    [(999, "10", 99), (1, "10", 0), (101, "2.5", 2), (100, "100", 100), (12_345, "0", 0)],
)
def test_reward_rounds_down_to_the_kopeck(amount, percent, reward):
    assert level_reward_kop(amount, Decimal(percent)) == reward


def test_reward_rejects_bad_input():
    with pytest.raises(TypeError):
        level_reward_kop(10.5, Decimal(10))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        level_reward_kop(-1, Decimal(10))
    with pytest.raises(ValueError):
        level_reward_kop(100, Decimal(101))
    with pytest.raises(ValueError):
        level_reward_kop(100, Decimal("NaN"))


def test_only_external_payments_accrue():
    """A balance payment does not accrue a second time: the topup did (spec 4.14)."""
    assert is_external("merchant") and is_external("stars")
    assert not is_external("balance") and not is_external("bonus")


def test_chain_follows_referred_by_and_stops_at_three_or_a_cycle():
    referred_by = {"p": "a", "a": "b", "b": "c", "c": "d"}
    assert referral_chain("p", referred_by) == ("a", "b", "c")
    assert referral_chain("a", {"a": "b"}) == ("b",)
    assert referral_chain("x", {}) == ()
    assert referral_chain("p", {"p": "a", "a": "p"}) == ("a",)
    assert referral_chain("p", {"p": "a", "a": "b", "b": "a"}) == ("a", "b")


def test_switched_off_program_accrues_nothing():
    assert active_levels(ReferralSettings(levels=[Decimal(10), Decimal(5)])) == (
        Decimal(10),
        Decimal(5),
    )
    assert active_levels(ReferralSettings(enabled=False)) == ()
    off = active_levels(ReferralSettings(enabled=False, levels=[Decimal(10)]))
    entries = accrue(
        payment_id="p", amount_kop=100_000, chain=["a"], levels=off, withdrawal_enabled=True
    )
    assert entries == ()


def test_accrual_refuses_a_repeating_chain_and_extra_levels():
    with pytest.raises(ValueError):
        accrue(
            payment_id="p",
            amount_kop=1,
            chain=["a", "a"],
            levels=[Decimal(1)] * 2,
            withdrawal_enabled=True,
        )
    with pytest.raises(ValueError):
        accrue(
            payment_id="p",
            amount_kop=1,
            chain=["a"],
            levels=[Decimal(1)] * 4,
            withdrawal_enabled=True,
        )


# Reversal and annulment (spec 4.14, 3.3)


def _refund(journal, payment_id, ref, part, total, payment=100_000, new=True):
    return reverse(
        journal,
        payment_id,
        ref=ref,
        refund_amount=part,
        refunded_total=total,
        payment_amount=payment,
        event_is_new=new,
    )


def _reversed(journal, entry):
    """What is reversed of an accrual now: reversals net of restores of won disputes."""
    return -sum(
        e.amount_kop
        for e in journal
        if e.kind in (REVERSAL[e.journal], RESTORE[e.journal]) and e.slot == entry.slot
    )


REVERSAL = {"bonus": "referral_reversal", "referral": "reversal"}
RESTORE = {"bonus": "referral_restore", "referral": "restore"}


def _expected_refund(journal, accrued, part, total, payment):
    """Per accrual slot, what one event must reverse, from the journal before it is written."""
    expected = {}
    for e in accrued:
        left = e.amount_kop - _reversed(journal, e)
        expected[e.slot] = left if total >= payment else min(e.amount_kop * part // payment, left)
    return {slot: amount for slot, amount in expected.items() if amount > 0}


def _written(batch):
    return {e.slot: -e.amount_kop for e in batch}


def test_full_refund_mirrors_original_entries_without_reading_settings():
    bonus = accrue(
        payment_id="p1",
        amount_kop=100_000,
        chain=["a", "b"],
        levels=LEVELS,
        withdrawal_enabled=False,
    )
    other = accrue(
        payment_id="p2", amount_kop=50_000, chain=["a"], levels=LEVELS, withdrawal_enabled=True
    )
    reversal = _refund(bonus + other, "p1", "r1", 100_000, 100_000)
    assert [(e.journal, e.kind, e.customer_id, e.level, e.amount_kop, e.ref) for e in reversal] == [
        ("bonus", "referral_reversal", "a", 1, -10_000, "r1"),
        ("bonus", "referral_reversal", "b", 2, -3_000, "r1"),
    ]
    (mirror,) = _refund(other, "p2", "r2", 50_000, 50_000, 50_000)
    assert (mirror.journal, mirror.kind, mirror.amount_kop) == ("referral", "reversal", -5_000)


def test_partial_refunds_reverse_in_proportion_and_the_last_one_the_rest():
    """Owner's decision of 01.12.2026: floor per event, the full refund takes the remainder."""
    accrued = accrue(
        payment_id="p1",
        amount_kop=99_999,
        chain=["a", "b", "c"],
        levels=LEVELS,
        withdrawal_enabled=True,
    )
    assert [e.amount_kop for e in accrued] == [9_999, 2_999, 999]
    journal = list(accrued)
    first = fresh(journal, _refund(journal, "p1", "r1", 33_333, 33_333, 99_999))
    assert [e.amount_kop for e in first] == [-3_333, -999, -333]
    journal += first
    last = fresh(journal, _refund(journal, "p1", "r2", 66_666, 99_999, 99_999))
    assert [e.amount_kop for e in last] == [-6_666, -2_000, -666]
    journal += last
    assert [_reversed(journal, e) for e in accrued] == [9_999, 2_999, 999]
    assert all(referral_balance(journal, c) == 0 for c in "abc")


def test_repeated_events_and_a_dispute_after_a_full_refund_write_nothing():
    accrued = accrue(
        payment_id="p1", amount_kop=100_000, chain=["a"], levels=LEVELS, withdrawal_enabled=True
    )
    journal = list(accrued)
    journal += fresh(journal, _refund(journal, "p1", "r1", 30_000, 30_000))
    assert fresh(journal, _refund(journal, "p1", "r1", 30_000, 30_000)) == ()
    journal += fresh(journal, _refund(journal, "p1", "r2", 70_000, 100_000))
    assert fresh(journal, _refund(journal, "p1", "r2", 70_000, 100_000)) == ()
    assert _refund(journal, "p1", "d1", 100_000, 200_000) == ()
    assert referral_balance(journal, "a") == 0


@pytest.mark.parametrize("annul_first", [True, False])
def test_annulment_reverses_what_is_left_and_refunds_never_exceed(annul_first):
    accrued = accrue(
        payment_id="p1",
        amount_kop=100_000,
        chain=["a", "b"],
        levels=LEVELS,
        withdrawal_enabled=True,
    )
    journal = list(accrued)
    if not annul_first:
        journal += fresh(journal, _refund(journal, "p1", "r1", 40_000, 40_000))
    manual = annul(accrued[0], journal, comment="  накрутка  ", actor="owner-1")
    assert manual is not None
    assert (manual.comment, manual.created_by, manual.ref) == ("накрутка", "owner-1", ANNULMENT_REF)
    assert manual.amount_kop == (-10_000 if annul_first else -6_000)
    journal += fresh(journal, [manual])
    assert annul(accrued[0], journal, comment="ещё раз", actor="owner-1") is None
    journal += fresh(journal, _refund(journal, "p1", "r2", 60_000, 100_000))
    assert [_reversed(journal, e) for e in accrued] == [10_000, 3_000]
    assert referral_balance(journal, "a") == 0 and referral_balance(journal, "b") == 0


def test_annulment_needs_a_comment_and_an_accrual():
    (entry,) = accrue(
        payment_id="p1", amount_kop=1_000, chain=["a"], levels=LEVELS, withdrawal_enabled=False
    )
    with pytest.raises(InvalidInput):
        annul(entry, [entry], comment="   ", actor="owner-1")
    with pytest.raises(ValueError):
        annul(entry, [entry], comment="x", actor="")
    (mirror,) = _refund([entry], "p1", "r1", 1_000, 1_000, 1_000)
    with pytest.raises(ValueError):
        annul(mirror, [entry, mirror], comment="x", actor="owner-1")
    assert annul(entry, [entry], comment="x", actor="o").kind == "referral_reversal"


@pytest.mark.parametrize(
    ("ref", "part", "total", "payment"),
    [("", 1, 1, 1), (ANNULMENT_REF, 1, 1, 1), ("r", 0, 1, 1), ("r", 2, 1, 2), ("r", 1, 1, 0)],
)
def test_reverse_rejects_bad_events(ref, part, total, payment):
    with pytest.raises(ValueError):
        reverse(
            [],
            "p1",
            ref=ref,
            refund_amount=part,
            refunded_total=total,
            payment_amount=payment,
            event_is_new=True,
        )


def _net(journal, accrued):
    return [e.amount_kop - _reversed(journal, e) for e in accrued]


@pytest.mark.parametrize("on", [True, False])
def test_won_dispute_restores_what_it_reversed_once(on):
    """Owner's decision of 01.12.2026: charged_back -> succeeded gives the accruals back."""
    accrued = accrue(
        payment_id="p1", amount_kop=100_000, chain=["a", "b"], levels=LEVELS, withdrawal_enabled=on
    )
    journal = list(accrued)
    journal += fresh(journal, _refund(journal, "p1", "r1", 40_000, 40_000))
    before = _net(journal, accrued)
    assert before == [6_000, 1_800]
    journal += fresh(journal, _refund(journal, "p1", "d1", 100_000, 140_000))
    assert _net(journal, accrued) == [0, 0]
    won = fresh(journal, restore_after_dispute(journal, "p1", "d1"))
    kind = "restore" if on else "referral_restore"
    assert [(e.kind, e.customer_id, e.level, e.amount_kop, e.ref) for e in won] == [
        (kind, "a", 1, 6_000, "d1:won"),
        (kind, "b", 2, 1_800, "d1:won"),
    ]
    journal += won
    assert _net(journal, accrued) == before
    assert fresh(journal, restore_after_dispute(journal, "p1", "d1")) == ()
    assert fresh(journal, _refund(journal, "p1", "d1", 100_000, 140_000)) == ()
    assert fresh(journal, _refund(journal, "p1", "r1", 40_000, 40_000)) == ()
    assert restore_after_dispute(journal, "p1", "r9") == ()
    assert earned_by_level(journal, "a")[1] == 6_000


def test_annulment_after_a_dispute_stays_and_the_restore_returns_only_the_dispute():
    accrued = accrue(
        payment_id="p1", amount_kop=100_000, chain=["a"], levels=LEVELS, withdrawal_enabled=True
    )
    journal = list(accrued)
    journal += fresh(journal, _refund(journal, "p1", "d1", 50_000, 50_000))
    manual = annul(accrued[0], journal, comment="накрутка", actor="owner")
    assert manual is not None and manual.amount_kop == -5_000 and manual.ref == ANNULMENT_REF
    journal += fresh(journal, [manual])
    journal += fresh(journal, restore_after_dispute(journal, "p1", "d1"))
    assert referral_balance(journal, "a") == 5_000, "only what the dispute took comes back"
    again = annul(accrued[0], journal, comment="и это", actor="owner")
    assert again is not None and again.amount_kop == -5_000 and again.ref == f"{ANNULMENT_REF}:1"
    journal += fresh(journal, [again])
    assert referral_balance(journal, "a") == 0
    assert annul(accrued[0], journal, comment="ещё", actor="owner") is None


def test_annulment_with_nothing_left_after_a_full_dispute_writes_nothing():
    accrued = accrue(
        payment_id="p1", amount_kop=100_000, chain=["a"], levels=LEVELS, withdrawal_enabled=True
    )
    journal = list(accrued)
    journal += fresh(journal, _refund(journal, "p1", "d1", 100_000, 100_000))
    assert annul(accrued[0], journal, comment="x", actor="owner") is None
    journal += fresh(journal, restore_after_dispute(journal, "p1", "d1"))
    assert referral_balance(journal, "a") == 10_000


@pytest.mark.parametrize("ref", ["", ANNULMENT_REF, f"{ANNULMENT_REF}:1", "d1:won"])
def test_restore_and_reverse_reject_reserved_refs(ref):
    with pytest.raises(ValueError):
        restore_after_dispute([], "p1", ref)
    with pytest.raises(ValueError):
        reverse(
            [],
            "p1",
            ref=ref,
            refund_amount=1,
            refunded_total=1,
            payment_amount=1,
            event_is_new=True,
        )


def test_a_repeated_event_reverses_nothing_even_with_other_amounts():
    """Level 2 got no row from the first event, and the repeat claims a full refund."""
    accrued = accrue(
        payment_id="p1",
        amount_kop=100_000,
        chain=["a", "b"],
        levels=[Decimal(10), Decimal("0.01")],
        withdrawal_enabled=True,
    )
    assert [e.amount_kop for e in accrued] == [10_000, 10]
    journal = list(accrued)
    first = _refund(journal, "p1", "r1", 1_000, 1_000)
    assert [(e.customer_id, e.amount_kop) for e in first] == [("a", -100)]
    journal += first
    assert _refund(journal, "p1", "r1", 1_000, 100_000) == (), "the journal knows r1"
    assert _refund(journal, "p1", "r9", 1_000, 100_000, new=False) == (), "the event row exists"


def test_dispute_with_a_recorded_win_goes_to_manual_review():
    """Spec 4.14: a replay of the first webhook after a win is not processed automatically."""
    accrued = accrue(
        payment_id="p1", amount_kop=100_000, chain=["a"], levels=LEVELS, withdrawal_enabled=True
    )
    journal, recorded = list(accrued), set()
    ref = dispute_ref("p1", "d1", recorded)
    assert ref == "d1"
    recorded.add(ref)
    journal += fresh(journal, _refund(journal, "p1", ref, 100_000, 100_000))
    journal += fresh(journal, restore_after_dispute(journal, "p1", ref))
    recorded.add("d1:won")
    before = list(journal)
    assert dispute_ref("p1", "d1", recorded) == ManualReview("p1", "d1", "dispute_after_win")
    assert journal == before and referral_balance(journal, "a") == 10_000
    new = dispute_ref("p1", "d2", recorded)
    assert new == "d2"
    taken = fresh(journal, _refund(journal, "p1", new, 100_000, 100_000))
    assert [(e.kind, e.amount_kop, e.ref) for e in taken] == [("reversal", -10_000, "d2")]


@pytest.mark.parametrize("bad", ["", "d1:won", ANNULMENT_REF, f"{ANNULMENT_REF}:1"])
def test_dispute_ref_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        dispute_ref("p1", bad, set())


def test_restore_touches_only_its_payment():
    journal = []
    for payment_id in ("p1", "p2"):
        accrued = accrue(
            payment_id=payment_id,
            amount_kop=100_000,
            chain=["a"],
            levels=LEVELS,
            withdrawal_enabled=True,
        )
        journal += accrued
        journal += fresh(journal, _refund(journal, payment_id, "d1", 100_000, 100_000))
    won = restore_after_dispute(journal, "p1", "d1")
    assert [(e.payment_id, e.amount_kop) for e in won] == [("p1", 10_000)]


def test_earned_per_level_is_accruals_minus_reversals_in_both_journals():
    a = accrue(
        payment_id="p1",
        amount_kop=100_000,
        chain=["u", "v"],
        levels=LEVELS,
        withdrawal_enabled=False,
    )
    b = accrue(
        payment_id="p2", amount_kop=200_000, chain=["u"], levels=LEVELS, withdrawal_enabled=True
    )
    journal = [*a, *b, *_refund(a, "p1", "r1", 100_000, 100_000)]
    assert earned_by_level(journal, "u") == {1: 20_000, 2: 0, 3: 0}
    assert earned_by_level(journal, "v") == {1: 0, 2: 0, 3: 0}


@pytest.mark.parametrize(
    "fields",
    [
        dict(journal="referral", kind="reward", amount_kop=0, level=1, payment_id="p"),
        dict(journal="referral", kind="reward", amount_kop=-1, level=1, payment_id="p"),
        dict(journal="bonus", kind="reward", amount_kop=1, level=1, payment_id="p"),
        dict(journal="referral", kind="reward", amount_kop=1, level=4, payment_id="p"),
        dict(journal="referral", kind="reward", amount_kop=1, level=1),
        dict(journal="referral", kind="hold", amount_kop=-1, withdrawal_id="w", level=1),
        dict(journal="referral", kind="release", amount_kop=1),
        dict(
            journal="referral",
            kind="reward",
            amount_kop=1,
            level=1,
            payment_id="p",
            comment="c",
            created_by="o",
        ),
        dict(
            journal="referral", kind="reversal", amount_kop=-1, level=1, payment_id="p", comment="c"
        ),
        dict(journal="referral", kind="reversal", amount_kop=-1, level=1, payment_id="p"),
        dict(journal="referral", kind="restore", amount_kop=1, level=1, payment_id="p", ref="d1"),
        dict(
            journal="referral", kind="restore", amount_kop=-1, level=1, payment_id="p", ref="d1:won"
        ),
        dict(journal="bonus", kind="restore", amount_kop=1, level=1, payment_id="p", ref="d1:won"),
        dict(
            journal="referral",
            kind="reversal",
            amount_kop=-1,
            level=1,
            payment_id="p",
            ref="d1:won",
        ),
        dict(journal="referral", kind="reward", amount_kop=1, level=1, payment_id="p", ref="r"),
        dict(
            journal="referral",
            kind="reversal",
            amount_kop=-1,
            level=1,
            payment_id="p",
            ref="r1",
            comment="c",
            created_by="o",
        ),
        dict(
            journal="referral",
            kind="reversal",
            amount_kop=-1,
            level=1,
            payment_id="p",
            ref=ANNULMENT_REF,
        ),
    ],
)
def test_journal_entry_rejects_rows_the_tables_reject(fields):
    with pytest.raises((ValueError, TypeError)):
        JournalEntry(customer_id="u", **fields)


# Withdrawal requests (spec 4.14)


def test_request_holds_the_amount():
    hold = _hold()
    assert (hold.journal, hold.kind, hold.amount_kop, hold.withdrawal_id) == (
        "referral",
        "hold",
        -20_000,
        "w1",
    )


def test_hold_takes_exactly_the_balance_and_not_a_kopeck_more():
    assert _hold(amount_kop=20_000, balance_kop=20_000).amount_kop == -20_000
    with pytest.raises(InsufficientFunds) as short:
        _hold(amount_kop=20_000, balance_kop=19_999)
    assert short.value.shortfall_kop == 1


def test_request_refusals():
    with pytest.raises(Conflict) as pending:
        _hold(has_pending=True)
    assert pending.value.code == "withdrawal_pending"
    with pytest.raises(InvalidInput) as details:
        _hold(has_details=False)
    assert details.value.code == "payout_details_missing"
    with pytest.raises(InvalidInput) as minimum:
        _hold(amount_kop=9_999)
    assert minimum.value.code == "withdrawal_below_min"
    assert _hold(method="sbp", amount_kop=5_000).amount_kop == -5_000
    with pytest.raises(InsufficientFunds) as short:
        _hold(balance_kop=15_000)
    assert short.value.shortfall_kop == 5_000
    with pytest.raises(InsufficientFunds) as negative:
        _hold(balance_kop=-3_000)
    assert negative.value.shortfall_kop == 23_000
    with pytest.raises(InvalidInput):
        _hold(amount_kop=0)


def test_withdrawal_off_keeps_the_balance_withdrawable():
    off = WithdrawalSettings(enabled=False, methods=["card"], min_kop=WITHDRAWAL.min_kop)
    assert _hold(settings=off).amount_kop == -20_000


def test_request_needs_a_method_still_enabled():
    only_sbp = WithdrawalSettings(enabled=True, methods=["sbp"], min_kop=WITHDRAWAL.min_kop)
    with pytest.raises(InvalidInput) as caught:
        _hold(settings=only_sbp)
    assert caught.value.code == "withdrawal_method_disabled"
    with pytest.raises(InvalidInput):
        _hold(settings=WithdrawalSettings(enabled=False, min_kop=WITHDRAWAL.min_kop))
    assert _hold(settings=only_sbp, method="sbp").kind == "hold"


def test_a_hold_cannot_skip_the_check_of_the_details_shown():
    """`details_seen` has no default: leaving it out must not switch the check off (row 3.11)."""
    with pytest.raises(TypeError):
        withdrawal_hold(
            customer_id="u1",
            withdrawal_id="w1",
            method="card",
            amount_kop=20_000,
            balance_kop=50_000,
            settings=WITHDRAWAL,
            has_details=True,
            has_pending=False,
            details_updated_at=NOW,
        )


def test_a_hold_needs_the_details_the_customer_was_shown():
    """Row 3.11: details saved again after the confirm screen refuse the request."""
    shown = NOW - timedelta(minutes=5)
    with pytest.raises(Conflict) as caught:
        _hold(details_updated_at=NOW, details_seen=shown)
    assert caught.value.code == "payout_details_changed"
    assert _hold(details_updated_at=shown, details_seen=shown).kind == "hold"
    with pytest.raises(Conflict) as pending:
        _hold(details_updated_at=NOW, details_seen=shown, has_pending=True)
    assert pending.value.code == "withdrawal_pending"


def test_paid_is_status_only_and_reject_or_cancel_release():
    assert _decide("pending", "paid").entry is None
    assert _decide("pending", "paid").status == "paid"
    rejected = _decide("pending", "reject", reason="Реквизиты не совпадают")
    assert rejected.status == "rejected"
    assert rejected.entry is not None
    assert (rejected.entry.kind, rejected.entry.amount_kop) == ("release", 20_000)
    cancelled = _decide("pending", "cancel")
    assert cancelled.status == "cancelled" and cancelled.entry == rejected.entry


def test_reject_needs_a_reason():
    with pytest.raises(InvalidInput):
        _decide("pending", "reject", reason="  ")


_REPEATS = {("paid", "paid"), ("rejected", "reject")}


@pytest.mark.parametrize("status", ["paid", "rejected", "cancelled"])
@pytest.mark.parametrize("action", ["paid", "reject", "cancel"])
def test_only_pending_moves(status, action):
    if (status, action) in _REPEATS:
        return
    with pytest.raises(Stale):
        _decide(status, action, reason="r", decided_reason="r")


def test_the_owner_repeating_a_decision_gets_it_back_without_an_entry():
    """A retried «Выплачено» or «Отказ» returns the decision: its notice may be sent again."""
    paid = _decide("paid", "paid")
    assert (paid.status, paid.entry, paid.repeat) == ("paid", None, True)
    rejected = _decide(
        "rejected",
        "reject",
        reason=" Реквизиты не совпадают ",
        decided_reason=("Реквизиты не совпадают"),
    )
    assert (rejected.status, rejected.entry, rejected.repeat) == ("rejected", None, True)
    assert not _decide("pending", "paid").repeat


def test_a_rejection_repeated_with_another_reason_is_stale():
    with pytest.raises(Stale):
        _decide(
            "rejected", "reject", reason="Другая причина", decided_reason="Реквизиты не совпадают"
        )
    with pytest.raises(Stale):
        _decide("rejected", "reject", reason="  ", decided_reason="Реквизиты не совпадают")


def test_the_customer_cancelling_a_closed_request_is_stale():
    with pytest.raises(Stale):
        _decide("cancelled", "cancel")


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("cancelled", "withdrawal_cancelled"),
        ("paid", "withdrawal_decided"),
        ("rejected", "withdrawal_decided"),
    ],
)
def test_a_stale_cancel_says_how_the_request_closed(status, code):
    """The bot tells a cancel from a decision, which has its own notice (row 3.11)."""
    with pytest.raises(Stale) as stale:
        _decide(status, "cancel")
    assert stale.value.code == code


@given(
    status=st.sampled_from(["pending", "paid", "rejected", "cancelled"]),
    action=st.sampled_from(["paid", "reject", "cancel"]),
    reason=st.sampled_from(["Причина", " Причина ", "Другая", ""]),
)
def test_a_decision_moves_once_and_repeats_write_nothing(status, action, reason):
    decided_reason = "Причина" if status == "rejected" else None
    try:
        decision = _decide(status, action, reason=reason, decided_reason=decided_reason)
    except (Stale, InvalidInput):
        return
    if status == "pending":
        assert not decision.repeat
        assert (decision.entry is None) == (action == "paid")
        return
    assert decision.repeat and decision.entry is None and decision.status == status
    assert action != "cancel"
    assert action != "reject" or reason.strip() == decided_reason


# Flags for the owner (spec 4.14)


def _source(invitee="i1", payer=111, days_ago=30, reward=1_000, refunded=False):
    return RewardSource(
        invitee_id=invitee,
        payer_tg_user_id=payer,
        paid_at=NOW - timedelta(days=days_ago),
        reward_kop=reward,
        refunded=refunded,
    )


def test_flags():
    def flags(sources, me=999):
        return withdrawal_flags(requester_tg_user_id=me, sources=sources, now=NOW)

    assert flags([_source(), _source("i2", payer=222)]) == ()
    assert flags([_source(payer=999)]) == ("self_invite",)
    assert flags([_source(payer=999)], me=None) == ()
    assert flags([_source("i1", 5), _source("i2", 5)]) == ("shared_payer",)
    assert flags([_source("i1", 5), _source("i1", 5)]) == ()
    assert flags([_source(refunded=True)]) == ("refunded_referrals",)
    assert flags([_source(days_ago=1, reward=501), _source(reward=500)]) == ("young_referrals",)
    assert flags([_source(days_ago=1, reward=500), _source(reward=500)]) == ()
    assert flags([_source(days_ago=7, reward=1)]) == ("young_referrals",)
    assert flags([]) == ()
    everything = [_source("i1", 999, 1, refunded=True), _source("i2", 999, 1)]
    assert flags(everything) == (
        "self_invite",
        "shared_payer",
        "refunded_referrals",
        "young_referrals",
    )


# Welcome discount (spec 4.5)


def test_first_purchase_ignores_topups_and_counts_balance_payments():
    assert is_first_purchase([])
    assert is_first_purchase(["topup", "topup"])
    assert not is_first_purchase(["topup", "purchase"])
    assert not is_first_purchase(["renewal"])


def test_welcome_discount_only_for_the_invited_first_purchase():
    on = ReferralSettings(welcome_percent=Decimal(7))
    assert welcome_percent(on, referred=True, first_purchase=True) == Decimal(7)
    assert welcome_percent(on, referred=False, first_purchase=True) == 0
    assert welcome_percent(on, referred=True, first_purchase=False) == 0
    off = ReferralSettings(enabled=False, welcome_percent=Decimal(7))
    assert welcome_percent(off, referred=True, first_purchase=True) == 0


# Properties

amounts = st.integers(min_value=0, max_value=10**12)
percents = st.decimals(min_value=0, max_value=100, places=2, allow_nan=False)
level_lists = st.lists(percents, min_size=1, max_size=3)
chains = st.lists(st.sampled_from("abcdef"), max_size=3, unique=True)
payment_kop = st.integers(min_value=10_000, max_value=5_000_000)  # 100 ₽ to 50 000 ₽


@given(amount=amounts, levels=level_lists, chain=chains, on=st.booleans())
def test_accrual_never_exceeds_the_percent_and_stops_with_the_chain(amount, levels, chain, on):
    entries = accrue(
        payment_id="p", amount_kop=amount, chain=chain, levels=levels, withdrawal_enabled=on
    )
    assert len(entries) <= min(len(chain), len(levels))
    for e in entries:
        assert e.level is not None and e.level <= len(chain)
        assert e.customer_id == chain[e.level - 1]
        exact = Fraction(amount) * Fraction(levels[e.level - 1]) / 100
        assert exact - 1 < e.amount_kop <= exact
        assert e.journal == ("referral" if on else "bonus")
    again = accrue(
        payment_id="p", amount_kop=amount, chain=chain, levels=levels, withdrawal_enabled=on
    )
    assert [e.key for e in again] == [e.key for e in entries]
    assert fresh(entries, again) == ()


@given(
    amount=st.integers(min_value=1, max_value=10**12),
    levels=level_lists,
    chain=chains,
    on=st.booleans(),
    data=st.data(),
)
def test_reversals_never_exceed_and_a_full_refund_reverses_exactly(amount, levels, chain, on, data):
    """Any split and order of refunds, annulments and repeats (owner's decision of 01.12.2026)."""
    accrued = accrue(
        payment_id="p", amount_kop=amount, chain=chain, levels=levels, withdrawal_enabled=on
    )
    cuts = sorted(data.draw(st.sets(st.integers(1, max(1, amount - 1)), max_size=4)))
    cuts = [c for c in cuts if c < amount]
    parts = [b - a for a, b in zip([0, *cuts], [*cuts, amount], strict=True)]
    parts = data.draw(st.permutations(parts))
    full = data.draw(st.booleans())
    if not full:
        parts = parts[: data.draw(st.integers(0, len(parts) - 1))]
    steps = [("refund", part) for part in parts]
    if accrued:
        steps += [("annul", e) for e in data.draw(st.lists(st.sampled_from(accrued), max_size=3))]
    steps = data.draw(st.permutations(steps))
    journal = list(accrued)
    events, total = [], 0
    for index, (name, value) in enumerate(steps):
        if name == "refund":
            total += value
            event = (f"r{index}", value, total)
            expected = _expected_refund(journal, accrued, value, total, amount)
            written = fresh(journal, _refund(journal, "p", *event, payment=amount))
            assert _written(written) == expected
            journal += written
            events.append(event)
        else:
            manual = annul(value, journal, comment="правила", actor="o")
            journal += fresh(journal, [manual] if manual else [])
        if events and data.draw(st.booleans()):
            again = data.draw(st.sampled_from(events))
            assert _refund(journal, "p", *again, payment=amount) == ()
            assert _refund(journal, "p", *again, payment=amount, new=False) == ()
        for e in accrued:
            assert 0 <= _reversed(journal, e) <= e.amount_kop
    annulled = {e.slot for e in journal if e.ref == ANNULMENT_REF}
    if not full and not any(name == "annul" for name, _ in steps):
        for e in accrued:
            floors = sum(e.amount_kop * part // amount for _, part, _ in events)
            assert _reversed(journal, e) == floors
    for e in accrued:
        if full or e.slot in annulled:
            assert _reversed(journal, e) == e.amount_kop
        else:
            assert _reversed(journal, e) <= e.amount_kop * total // amount
    if full:
        assert _refund(journal, "p", "dispute", amount, total + amount, payment=amount) == ()
        for customer in chain:
            assert referral_balance(journal, customer) == 0
            assert set(earned_by_level(journal, customer).values()) == {0}
    assert len({e.key for e in journal}) == len(journal)


@given(
    amount=st.integers(min_value=1, max_value=10**9),
    levels=level_lists,
    chain=chains,
    on=st.booleans(),
    data=st.data(),
)
def test_won_dispute_returns_the_levels_to_before_the_dispute(amount, levels, chain, on, data):
    """Owner's decision of 01.12.2026; an annulment after the dispute is never undone."""
    accrued = accrue(
        payment_id="p", amount_kop=amount, chain=chain, levels=levels, withdrawal_enabled=on
    )
    journal, total = list(accrued), 0
    for index, part in enumerate(data.draw(st.lists(st.integers(1, amount), max_size=2))):
        total += part
        journal += fresh(journal, _refund(journal, "p", f"r{index}", part, total, payment=amount))
    if accrued and data.draw(st.booleans()):
        manual = annul(data.draw(st.sampled_from(accrued)), journal, comment="x", actor="o")
        journal += fresh(journal, [manual] if manual else [])
    before = _net(journal, accrued)
    part = data.draw(st.integers(1, amount))
    taken = fresh(journal, _refund(journal, "p", "d", part, total + part, payment=amount))
    journal += taken
    late: tuple[JournalEntry, ...] = ()
    if accrued and data.draw(st.booleans()):
        manual = annul(data.draw(st.sampled_from(accrued)), journal, comment="y", actor="o")
        late = fresh(journal, [manual] if manual else [])
        journal += late
    won = fresh(journal, restore_after_dispute(journal, "p", "d"))
    assert _written(won) == {slot: -kop for slot, kop in _written(taken).items()}
    journal += won
    late_by_slot = _written(late)
    assert _net(journal, accrued) == [
        kop - late_by_slot.get(e.slot, 0) for e, kop in zip(accrued, before, strict=True)
    ]
    assert fresh(journal, restore_after_dispute(journal, "p", "d")) == ()
    for e in accrued:
        assert 0 <= _reversed(journal, e) <= e.amount_kop
    assert len({e.key for e in journal}) == len(journal)


@given(balance=st.integers(min_value=-(10**7), max_value=10**7), data=st.data())
def test_hold_and_release_round_trip(balance, data):
    near = st.integers(-2, 2).map(lambda delta: max(1, balance + delta))
    amount = data.draw(st.one_of(near, st.integers(min_value=1, max_value=10**7)))
    try:
        hold = _hold(amount_kop=amount, balance_kop=balance)
    except InsufficientFunds as error:
        assert balance < amount and error.shortfall_kop == amount - balance
        return
    except InvalidInput:
        assert amount < WITHDRAWAL.min_kop.card
        return
    assert balance + hold.amount_kop >= 0
    decision = decide_withdrawal(
        "pending", "cancel", customer_id="u1", withdrawal_id="w1", amount_kop=amount
    )
    assert decision.entry is not None
    assert referral_balance([hold, decision.entry], "u1") == 0
    assert hold.key != decision.entry.key


class ReferralMachine(RuleBasedStateMachine):
    """Accruals, refunds, annulments, toggles and withdrawals in any order (spec 4.14)."""

    payments = Bundle("payments")
    accruals = Bundle("accruals")
    requests = Bundle("requests")

    @initialize(
        parents=st.lists(st.integers(min_value=-1, max_value=6), min_size=6, max_size=6),
        levels=st.lists(st.decimals(min_value=1, max_value=30, places=2), min_size=1, max_size=3),
    )
    def setup(self, parents, levels):
        self.users = [f"u{i}" for i in range(6)]
        # Each user is invited by an earlier one or by nobody: no cycles (spec 4.14).
        self.referred_by = {
            user: (self.users[p % i] if i and p >= 0 else None)
            for i, (user, p) in enumerate(zip(self.users, parents, strict=True))
        }
        self.levels = levels
        self.withdrawal_on = True
        self.journal: list[JournalEntry] = []
        self.balance = dict.fromkeys(self.users, 0)  # bot_users.referral_balance_kop
        self.paid: dict[str, tuple[str, int, bool]] = {}
        self.accrued: dict[str, tuple[JournalEntry, ...]] = {}
        self.refunds: dict[str, list[tuple[str, int, int]]] = {}  # ref, part, refunded total
        self.annulled: set[tuple[object, ...]] = set()
        self.won: set[str] = set()  # refs of disputes won
        self.taken: dict[str, dict[tuple[object, ...], int]] = {}  # ref -> what it reversed
        self.status: dict[str, str] = {}
        self.left_pending: dict[str, int] = {}
        self.requested: dict[str, tuple[str, int]] = {}

    def _write(self, batch) -> tuple[JournalEntry, ...]:
        written = fresh(self.journal, batch)
        for entry in written:
            self.journal.append(entry)
            if entry.journal == "referral":
                self.balance[entry.customer_id] += entry.amount_kop
        return written

    @rule(on=st.booleans())
    def toggle_withdrawal(self, on):
        self.withdrawal_on = on

    @rule(target=payments, payer=st.integers(0, 5), amount=st.one_of(payment_kop, amounts))
    def pay(self, payer, amount):
        payment_id = f"p{len(self.paid)}"
        user = self.users[payer]
        chain = referral_chain(user, self.referred_by)
        entries = accrue(
            payment_id=payment_id,
            amount_kop=amount,
            chain=chain,
            levels=self.levels,
            withdrawal_enabled=self.withdrawal_on,
        )
        assert user not in {e.customer_id for e in entries}
        assert self._write(entries) == entries
        self.paid[payment_id] = (user, amount, self.withdrawal_on)
        self.accrued[payment_id] = entries
        return payment_id

    @rule(target=accruals, payment_id=payments, data=st.data())
    def pick_accrual(self, payment_id, data):
        entries = self.accrued[payment_id]
        return multiple(data.draw(st.sampled_from(entries))) if entries else multiple()

    @rule(payment_id=payments)
    def repeat_event(self, payment_id):
        user, amount, on = self.paid[payment_id]
        again = accrue(
            payment_id=payment_id,
            amount_kop=amount,
            chain=referral_chain(user, self.referred_by),
            levels=self.levels,
            withdrawal_enabled=on,
        )
        assert [e.key for e in again] == [e.key for e in self.accrued[payment_id]]
        assert self._write(again) == ()

    def _refund_event(self, payment_id, event):
        _, amount, _ = self.paid[payment_id]
        return _refund(self.journal, payment_id, *event, payment=amount)

    @rule(payment_id=payments, data=st.data())
    def refund_or_dispute(self, payment_id, data):
        _, amount, _ = self.paid[payment_id]
        if amount == 0:
            return
        events = self.refunds.setdefault(payment_id, [])
        total = self._effective_total(payment_id)
        rest = max(1, amount - total)
        part = data.draw(st.one_of(st.just(rest), st.integers(1, amount)))
        event = (f"{payment_id}r{len(events)}", part, total + part)
        expected = _expected_refund(
            self.journal, self.accrued[payment_id], part, total + part, amount
        )
        written = _written(self._write(self._refund_event(payment_id, event)))
        assert written == expected
        self.taken[event[0]] = written
        events.append(event)

    def _effective_total(self, payment_id):
        """Refunded so far: a won dispute no longer counts (owner's decision of 01.12.2026)."""
        events = self.refunds.get(payment_id, [])
        return sum(part for ref, part, _ in events if ref not in self.won)

    @rule(payment_id=payments, data=st.data())
    def win_dispute(self, payment_id, data):
        # Only the latest event can be a dispute being won: charged_back -> succeeded (spec 4.5).
        events = self.refunds.get(payment_id)
        if not events:
            return
        ref = events[-1][0]
        written = self._write(restore_after_dispute(self.journal, payment_id, ref))
        if ref in self.won:
            assert written == (), "a repeated win writes nothing"
            return
        assert _written(written) == {slot: -kop for slot, kop in self.taken[ref].items()}
        self.annulled -= {e.slot for e in written}
        self.won.add(ref)

    @rule(payment_id=payments, data=st.data())
    def repeat_refund(self, payment_id, data):
        # A recorded event comes back with event_is_new=False (see `reverse`); one that wrote an
        # entry is refused by its ref as well, whatever happened since.
        events = self.refunds.get(payment_id)
        if not events:
            return
        ref, part, total = data.draw(st.sampled_from(events))
        _, amount, _ = self.paid[payment_id]
        assert _refund(self.journal, payment_id, ref, part, total, amount, new=False) == ()
        if self.taken[ref]:
            assert _refund(self.journal, payment_id, ref, part, amount, amount) == ()

    @rule(entry=accruals)
    def annul_by_owner(self, entry):
        manual = annul(entry, self.journal, comment="правила", actor="owner")
        if manual is None:
            assert _reversed(self.journal, entry) == entry.amount_kop
        else:
            assert self._write([manual]) == (manual,)
        self.annulled.add(entry.slot)

    @rule(
        target=requests,
        method=st.sampled_from(["sbp", "card"]),
        has_details=st.sampled_from([True, True, True, False]),
        data=st.data(),
    )
    def request(self, method, has_details, data):
        # Mostly customers with money and amounts around their balance, so holds succeed.
        rich = [u for u in self.users if self.balance[u] > 0]
        user = data.draw(st.sampled_from(rich or self.users))
        top = max(2 * self.balance[user], 20_000)
        low = WITHDRAWAL.min_kop.for_method(method)
        amount = data.draw(
            st.one_of(
                st.integers(min_value=low, max_value=max(low, self.balance[user])),
                st.integers(-2, 2).map(lambda delta: max(1, self.balance[user] + delta)),
                st.integers(min_value=1, max_value=top),
            )
        )
        withdrawal_id = f"w{len(self.requested)}"
        pending = any(
            self.requested[w][0] == user and s == "pending" for w, s in self.status.items()
        )
        before = self.balance[user]
        try:
            hold = withdrawal_hold(
                customer_id=user,
                withdrawal_id=withdrawal_id,
                method=method,
                amount_kop=amount,
                balance_kop=before,
                settings=WITHDRAWAL,
                has_details=has_details,
                has_pending=pending,
                details_updated_at=NOW if has_details else None,
                details_seen=NOW,
            )
        except Conflict as error:
            if isinstance(error, InsufficientFunds):
                assert not pending and has_details and before < amount
            else:
                assert pending
            return multiple()
        except InvalidInput:
            assert not pending
            assert not has_details or amount < WITHDRAWAL.min_kop.for_method(method)
            return multiple()
        assert not pending and has_details and before >= amount
        assert self._write([hold]) == (hold,)
        assert self.balance[user] >= 0, "a hold never overdraws"
        self.requested[withdrawal_id] = (user, amount)
        self.status[withdrawal_id] = "pending"
        self.left_pending[withdrawal_id] = 0
        return withdrawal_id

    @rule(withdrawal_id=requests, action=st.sampled_from(["paid", "reject", "cancel"]))
    def decide(self, withdrawal_id, action):
        user, amount = self.requested[withdrawal_id]
        try:
            decision = decide_withdrawal(
                self.status[withdrawal_id],  # type: ignore[arg-type]
                action,
                customer_id=user,
                withdrawal_id=withdrawal_id,
                amount_kop=amount,
                reason="нарушение",
                decided_reason="нарушение" if self.status[withdrawal_id] == "rejected" else None,
            )
        except Stale:
            assert self.status[withdrawal_id] != "pending"
            return
        if decision.repeat:
            assert decision.entry is None and decision.status == self.status[withdrawal_id]
            return
        if decision.entry is not None:
            assert self._write([decision.entry]) == (decision.entry,)
        self.status[withdrawal_id] = decision.status
        self.left_pending[withdrawal_id] += 1

    @invariant()
    def balance_is_the_sum_of_the_journal(self):
        for user in getattr(self, "users", []):
            assert self.balance[user] == referral_balance(self.journal, user)

    @invariant()
    def keys_are_unique(self):
        if hasattr(self, "journal"):
            assert len({e.key for e in self.journal}) == len(self.journal)

    @invariant()
    def only_reversals_take_a_balance_below_zero(self):
        for user in getattr(self, "users", []):
            reversals = sum(
                e.amount_kop
                for e in self.journal
                if e.journal == "referral" and e.kind == "reversal" and e.customer_id == user
            )
            assert self.balance[user] - reversals >= 0

    @invariant()
    def reversals_never_exceed_and_full_refunds_reverse_exactly(self):
        for payment_id, accrued in getattr(self, "accrued", {}).items():
            _, amount, _ = self.paid[payment_id]
            full = amount > 0 and self._effective_total(payment_id) >= amount
            for entry in accrued:
                done = _reversed(self.journal, entry)
                assert 0 <= done <= entry.amount_kop
                if full or entry.slot in self.annulled:
                    assert done == entry.amount_kop

    @invariant()
    def each_request_leaves_pending_at_most_once(self):
        for withdrawal_id, count in getattr(self, "left_pending", {}).items():
            status = self.status[withdrawal_id]
            assert count == (0 if status == "pending" else 1)
            kinds = [e.kind for e in self.journal if e.withdrawal_id == withdrawal_id]
            expected = ["hold", "release"] if status in ("rejected", "cancelled") else ["hold"]
            assert kinds == expected

    @invariant()
    def earned_per_level_matches_the_journals(self):
        for user in getattr(self, "users", []):
            earned = earned_by_level(self.journal, user)
            for level in (1, 2, 3):
                assert earned[level] == sum(
                    e.amount_kop for e in self.journal if e.customer_id == user and e.level == level
                )


# Four times the examples of the profile (tests/levels.py): 400 in `ci`, more in `money`.
ReferralMachine.TestCase.settings = settings(
    max_examples=4 * settings.default.max_examples, stateful_step_count=50
)
TestReferralMachine = ReferralMachine.TestCase
