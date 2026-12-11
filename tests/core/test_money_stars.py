"""Stars invoice amount and the pre-checkout check (spec 4.5, 8.6): examples and properties."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from vless_shopbot_core.consent import NO_DOCUMENTS
from vless_shopbot_core.errors import Conflict
from vless_shopbot_core.models import LegalEdition, Payment, SalesStatus
from vless_shopbot_core.money.stars import (
    CURRENCY,
    MAX_INVOICE_STARS,
    check_invoice_stars,
    checkout_refusal,
    invoice_amount,
)

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
TERMS = LegalEdition(id="t1", kind="terms", version=1, template_version=1, conditions_hash="h1")
OPEN = SalesStatus(can_sell_new=True, can_renew=True, merchant_ok=True, stars_ok=True)

stars = st.integers(min_value=1, max_value=100_000)
kinds = st.sampled_from(["purchase", "renewal", "upgrade", "devices"])


def payment(amount: int = 50, **changes) -> Payment:
    base = Payment(
        id="pay_1",
        kind="purchase",
        method="stars",
        status="pending",
        payer_tg_user_id=101,
        created_at=NOW,
        terms=TERMS,
        amount_stars=amount,
        expires_at=NOW + timedelta(minutes=60),
    )
    return replace(base, **changes)


def refusal(p: Payment | None, *, amount: int | None = None, **changes):
    args = {
        "currency": CURRENCY,
        "total_amount": p.amount_stars if amount is None and p else amount or 0,
        "now": NOW,
        "accepted": TERMS,
        "sales": OPEN,
    }
    return checkout_refusal(p, **{**args, **changes})


@given(stars)
def test_the_invoice_asks_exactly_the_stored_amount(amount):
    assert invoice_amount(payment(amount)) == amount


@pytest.mark.parametrize(
    "changes",
    [{"method": "merchant", "amount_stars": None, "amount_kop": 100}, {"amount_stars": None}],
)
def test_only_a_stars_payment_has_an_invoice(changes):
    with pytest.raises(ValueError):
        invoice_amount(payment(**changes))


@given(stars, kinds)
def test_a_pending_payment_for_its_exact_amount_is_accepted(amount, kind):
    assert refusal(payment(amount, kind=kind)) is None


@given(stars, st.integers(min_value=-100_000, max_value=100_000).filter(bool))
def test_any_other_amount_is_refused(amount, delta):
    assert refusal(payment(amount), amount=amount + delta) == "amount"


@given(st.text(max_size=5).filter(lambda value: value != CURRENCY))
def test_only_stars_are_accepted(currency):
    assert refusal(payment(), currency=currency) == "currency"


@given(st.integers(min_value=0, max_value=10_000))
def test_an_invoice_is_refused_from_its_expiry_on(seconds):
    p = payment()
    assert refusal(p, now=p.expires_at + timedelta(seconds=seconds)) == "expired"
    assert refusal(p, now=p.expires_at - timedelta(seconds=seconds + 1)) is None


@pytest.mark.parametrize("status", ["succeeded", "cancelled", "failed", "refunded", "charged_back"])
def test_a_payment_that_is_no_longer_pending_is_refused(status):
    # A paid invoice paid again would charge twice: Telegram asks before each charge.
    assert refusal(payment(status=status)) == "not_pending"


def test_a_payment_of_another_payer_or_method_is_refused():
    assert refusal(None, amount=50) == "not_found"
    merchant = payment(method="merchant", amount_stars=None, amount_kop=7500)
    assert refusal(merchant, amount=50) == "not_stars"
    assert refusal(payment(expires_at=None)) == "expired"


def test_the_accepted_terms_must_match_the_invoice_or_be_newer():
    changed = replace(TERMS, id="t2", version=2, conditions_hash="h2")
    older = replace(TERMS, id="t0", version=0, conditions_hash="h0")
    assert refusal(payment(), accepted=None) == "terms"
    assert refusal(payment(), accepted=older) == "terms"
    assert refusal(payment(), accepted=changed) is None
    assert refusal(payment(terms=NO_DOCUMENTS), accepted=None) is None


@given(kinds, st.booleans(), st.booleans(), st.booleans())
def test_the_bot_must_still_sell_or_renew_for_stars(kind, new, renew, stars_ok):
    sales = SalesStatus(can_sell_new=new, can_renew=renew, merchant_ok=True, stars_ok=stars_ok)
    open_for_it = (new if kind == "purchase" else renew) and stars_ok
    expected = None if open_for_it else "closed"
    assert refusal(payment(kind=kind), sales=sales) == expected


# The terms rule of the check (spec 8.6), as properties over editions

versions = st.integers(min_value=1, max_value=1_000)
hashes = st.sampled_from(["h1", "h2", "h3"])
templates = st.sampled_from([None, 1, 2])


def edition(version: int, conditions: str, template: int | None = 1, kind: str = "terms"):
    return LegalEdition(
        id=f"{kind}-{version}",
        kind=kind,
        version=version,
        template_version=template,
        conditions_hash=conditions,
    )


@given(versions, versions, hashes, templates)
def test_the_same_conditions_pass_whatever_the_edition_number(accepted, invoiced, h, template):
    """A new edition with the same conditions (a brand change) needs no new consent."""
    p = payment(terms=edition(invoiced, h, template))
    assert refusal(p, accepted=edition(accepted, h, template)) is None


@given(versions, hashes, hashes)
def test_other_conditions_in_the_same_or_an_older_edition_are_refused(invoiced, h, other):
    p = payment(terms=edition(invoiced, h))
    for version in {invoiced, max(1, invoiced - 1)}:
        expected = None if h == other else "terms"
        assert refusal(p, accepted=edition(version, other)) == expected


@given(versions, st.integers(min_value=1, max_value=50), hashes, hashes)
def test_a_newer_accepted_edition_passes(invoiced, newer_by, h, other):
    p = payment(terms=edition(invoiced, h))
    assert refusal(p, accepted=edition(invoiced + newer_by, other)) is None


@given(versions, st.integers(min_value=0, max_value=50), hashes)
def test_an_accepted_policy_never_counts_as_the_terms(invoiced, newer_by, h):
    p = payment(terms=edition(invoiced, h))
    assert refusal(p, accepted=edition(invoiced + newer_by, h, kind="policy")) == "terms"


@pytest.mark.parametrize("amount", [0, -1])
def test_an_invoice_for_no_stars_is_refused(amount):
    with pytest.raises(ValueError):
        invoice_amount(payment(amount))


@given(versions, st.integers(min_value=0, max_value=50), hashes, templates, templates)
def test_another_template_in_the_same_or_an_older_edition_is_refused(
    invoiced, older_by, h, template, other
):
    """Spec 8.6: the same hash under another template version is other conditions."""
    p = payment(terms=edition(invoiced, h, template))
    accepted = edition(max(1, invoiced - older_by), h, other)
    assert refusal(p, accepted=accepted) == (None if template == other else "terms")


def test_an_order_of_exactly_one_invoice_of_stars_fits():
    """Telegram takes at most 100 000 stars in one invoice (review B5): the cap itself fits."""
    check_invoice_stars(1)
    check_invoice_stars(MAX_INVOICE_STARS)
    with pytest.raises(Conflict) as caught:
        check_invoice_stars(MAX_INVOICE_STARS + 1)
    assert caught.value.code == "stars_invoice_limit"
    assert caught.value.message == (
        "Звёздами можно оплатить не больше 100 000 ⭐ за раз. Выберите другой способ оплаты."
    )


@given(stars, kinds, st.sampled_from(["pending", "succeeded", "failed"]))
def test_a_payment_on_review_is_never_charged(amount, kind, status):
    # Re-audit of 87e52e7: an invoice sent before the review must not be paid after it.
    assert refusal(payment(amount, kind=kind, status=status, review=True)) is not None
    if status == "pending":
        assert refusal(payment(amount, kind=kind, review=True)) == "review"
