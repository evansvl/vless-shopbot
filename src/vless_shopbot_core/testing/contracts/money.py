"""Contracts of Balance and Referrals: balances, topups, payments from the balance, withdrawal.

The money rules of row 1.7 (accruals, reversals, bonuses, «top up and pay») are in `money_rules`.
"""

from __future__ import annotations

import asyncio

from ...errors import (
    Conflict,
    InsufficientFunds,
    InvalidInput,
    NotFound,
    Stale,
    TemporaryFailure,
)
from ...models import Settlement, TopupRequest, WithdrawalRequest
from ._support import capability, contract, customer, fact, key, new_quote, raises
from .harness import Harness

TOPUP_KOP = 100_000
SMALL_TOPUP_KOP = 10_000  # 100 ₽: the standard shop accepts it and sells nothing that cheap
# A Luhn-valid test card number: the hint may show only its last four digits.
CARD = "4111 1111 1111 1111"


async def _balance_shop(h: Harness):
    """A standard shop with the main balance switched on (spec 4.13)."""
    s = await h.new_shop()
    await h.store_raw_setting(s, "balance.enabled", True)
    return s


async def _fund(b, s, c, amount: int) -> None:
    request = TopupRequest(request_key=key(s), amount_kop=amount, method="merchant")
    payment = await b.balance.topup(s, c.id, request)
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))


async def _funded(h: Harness, amount: int = TOPUP_KOP):
    """A shop and a customer whose main balance holds `amount` after a settled topup."""
    s = await _balance_shop(h)
    b = h.backends(s)
    c = await customer(h, s)
    await _fund(b, s, c, amount)
    return s, b, c


# Balance


@contract("Balance")
async def new_customer_has_empty_balances(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    account = await b.balance.account(s, c.id)
    assert (account.balance_kop, account.bonus_balance_kop) == (0, 0)
    page = await b.balance.history(s, c.id)
    assert page.entries == () and page.next_cursor is None
    with raises(NotFound):
        await h.backends(other).balance.account(other, c.id)


@contract("Balance")
async def topup_repeats_by_request_key(h: Harness) -> None:
    s = await _balance_shop(h)
    b = h.backends(s)
    c = await customer(h, s)
    request = TopupRequest(request_key=key(s), amount_kop=TOPUP_KOP, method="merchant")
    first = await b.balance.topup(s, c.id, request)
    again = await b.balance.topup(s, c.id, request)
    assert again.id == first.id
    assert (first.kind, first.method, first.status) == ("topup", "merchant", "pending")
    assert first.amount_kop == TOPUP_KOP and first.subscription_id is None
    assert (await b.balance.account(s, c.id)).balance_kop == 0


@contract("Balance")
async def settled_topup_credits_once(h: Harness) -> None:
    s = await _balance_shop(h)
    b = h.backends(s)
    c = await customer(h, s)
    request = TopupRequest(request_key=key(s), amount_kop=TOPUP_KOP, method="merchant")
    payment = await b.balance.topup(s, c.id, request)
    confirmed = fact(payment, b.clock.now())
    settled = await b.payments.settle(s, payment.id, confirmed)
    assert settled.kind == "topup" and settled.subscription_id is None
    assert (await b.payments.settle(s, payment.id, confirmed)).repeated
    assert (await b.balance.account(s, c.id)).balance_kop == TOPUP_KOP
    entries = (await b.balance.history(s, c.id)).entries
    assert [(e.account, e.kind, e.amount_kop) for e in entries] == [("balance", "topup", TOPUP_KOP)]
    assert entries[0].payment_id == payment.id
    assert await b.subscriptions.list(s, c.id) == [], "a topup creates no subscription"


@contract("Balance")
async def pay_without_funds_reports_the_shortfall(h: Harness) -> None:
    s, b, c = await _funded(h, SMALL_TOPUP_KOP)
    quote = await new_quote(b, s, c.id)
    assert quote.total_kop > SMALL_TOPUP_KOP
    with raises(InsufficientFunds) as caught:
        await b.balance.pay(s, c.id, quote.id, key(s))
    error = caught.value
    assert isinstance(error, InsufficientFunds)
    assert error.shortfall_kop == quote.total_kop - SMALL_TOPUP_KOP
    assert (await b.balance.account(s, c.id)).balance_kop == SMALL_TOPUP_KOP
    assert await b.subscriptions.list(s, c.id) == []


@contract("Balance")
async def pay_charges_once_and_applies_the_order(h: Harness) -> None:
    s, b, c = await _funded(h)
    quote = await new_quote(b, s, c.id)
    request_key = key(s)
    settled = await b.balance.pay(s, c.id, quote.id, request_key)
    assert settled.payment_id is not None and settled.subscription_id is not None
    again = await b.balance.pay(s, c.id, quote.id, request_key)
    assert again.payment_id == settled.payment_id
    assert again.subscription_id == settled.subscription_id
    assert (await b.balance.account(s, c.id)).balance_kop == TOPUP_KOP - quote.total_kop
    newest = (await b.balance.history(s, c.id)).entries[0]
    assert (newest.kind, newest.amount_kop) == ("charge", -quote.total_kop)
    assert newest.payment_id == settled.payment_id
    assert len(await b.subscriptions.list(s, c.id)) == 1


@contract("Balance")
async def a_balance_payment_records_the_terms_edition(h: Harness) -> None:
    """Spec 3.3 `payments.terms_document_id` is NOT NULL, 8.6: the edition the order was paid
    under, for a payment from the balance as for an invoice."""
    s, b, c = await _funded(h)
    legal = await b.legal.current(s)
    assert legal is not None
    settled = await b.balance.pay(s, c.id, (await new_quote(b, s, c.id)).id, key(s))
    assert settled.payment_id is not None
    payment = await b.payments.for_payer(s, settled.payment_id, c.tg_user_id)
    assert payment is not None and payment.method == "balance"
    edition = (payment.terms.kind, payment.terms.id, payment.terms.version)
    assert edition == (legal.terms.kind, legal.terms.id, legal.terms.version), payment.terms
    assert payment.terms.conditions_hash == legal.terms.conditions_hash


@contract("Balance")
async def concurrent_pays_never_overdraw(h: Harness) -> None:
    s = await _balance_shop(h)
    b = h.backends(s)
    c = await customer(h, s)
    quotes = [await new_quote(b, s, c.id) for _ in range(2)]
    price = quotes[0].total_kop
    await _fund(b, s, c, price)
    results = await asyncio.gather(
        *(b.balance.pay(s, c.id, q.id, key(s)) for q in quotes), return_exceptions=True
    )
    paid = [r for r in results if isinstance(r, Settlement)]
    refused = [r for r in results if isinstance(r, InsufficientFunds)]
    assert len(paid) == 1 and len(refused) == 1, results
    assert (await b.balance.account(s, c.id)).balance_kop == 0


@contract("Balance")
async def history_pages_newest_first(h: Harness) -> None:
    s, b, c = await _funded(h)
    quote = await new_quote(b, s, c.id)
    await b.balance.pay(s, c.id, quote.id, key(s))
    first = await b.balance.history(s, c.id, limit=1)
    assert len(first.entries) == 1 and first.next_cursor is not None
    second = await b.balance.history(s, c.id, cursor=first.next_cursor, limit=1)
    assert len(second.entries) == 1 and second.next_cursor is None
    assert [first.entries[0].kind, second.entries[0].kind] == ["charge", "topup"]
    assert first.entries[0].created_at >= second.entries[0].created_at
    total = sum(e.amount_kop for e in first.entries + second.entries)
    assert total == (await b.balance.account(s, c.id)).balance_kop


@contract("Balance")
async def pay_survives_a_temporary_failure(h: Harness) -> None:
    s, b, c = await _funded(h)
    quote = await new_quote(b, s, c.id)
    request_key = key(s)
    await h.fail_next(s, "pay")
    with raises(TemporaryFailure):
        await b.balance.pay(s, c.id, quote.id, request_key)
    assert (await b.balance.account(s, c.id)).balance_kop == TOPUP_KOP
    await b.balance.pay(s, c.id, quote.id, request_key)
    assert (await b.balance.account(s, c.id)).balance_kop == TOPUP_KOP - quote.total_kop


# Referrals


@contract("Referrals")
async def info_shows_own_code_and_invited(h: Harness) -> None:
    s = await h.new_shop()
    await capability(h, s, "referrals")
    b = h.backends(s)
    assert b.referrals is not None
    referrer = await customer(h, s)
    await customer(h, s, start=f"ref_{referrer.ref_code}")
    info = await b.referrals.info(s, referrer.id)
    assert info.ref_code == referrer.ref_code
    assert 1 <= len(info.levels) <= 3 and [lv.level for lv in info.levels][0] == 1
    assert info.levels[0].invited == 1
    assert info.payout in ("bonus", "withdrawal")
    assert info.referral_balance_kop == 0


@contract("Referrals")
async def payout_details_keep_only_a_hint(h: Harness) -> None:
    s = await h.new_shop()
    await capability(h, s, "referrals")
    b = h.backends(s)
    assert b.referrals is not None
    c = await customer(h, s)
    assert await b.referrals.payout_details(s, c.id) == []
    with raises(InvalidInput):
        await b.referrals.save_payout_details(s, c.id, "card", "1234")
    saved = await b.referrals.save_payout_details(s, c.id, "card", CARD)
    digits = CARD.replace(" ", "")
    assert saved.method == "card" and saved.hint.endswith(digits[-4:])
    assert digits not in saved.hint.replace(" ", "")
    await b.referrals.save_payout_details(s, c.id, "card", CARD)
    hints = await b.referrals.payout_details(s, c.id)
    assert [hint.method for hint in hints] == ["card"]
    assert digits not in repr(hints).replace(" ", "")


@contract("Balance")
async def topup_is_refused_with_balance_off_but_leftovers_spend(h: Harness) -> None:
    s, b, c = await _funded(h)
    await h.store_raw_setting(s, "balance.enabled", False)
    request = TopupRequest(request_key=key(s), amount_kop=TOPUP_KOP, method="merchant")
    with raises(Conflict) as caught:
        await b.balance.topup(s, c.id, request)
    assert getattr(caught.value, "code", None) == "balance_disabled"
    quote = await new_quote(b, s, c.id)
    settled = await b.balance.pay(s, c.id, quote.id, key(s))
    assert settled.payment_id is not None
    assert (await b.balance.account(s, c.id)).balance_kop == TOPUP_KOP - quote.total_kop


async def _referral_ready(h: Harness, credit: int):
    s = await h.new_shop()
    await capability(h, s, "referrals")
    b = h.backends(s)
    assert b.referrals is not None
    c = await customer(h, s)
    await b.referrals.save_payout_details(s, c.id, "card", CARD)
    if credit:
        await h.credit_referral(s, c.id, credit)
    return s, b, b.referrals, c


@contract("Referrals")
async def withdrawal_without_funds_is_refused(h: Harness) -> None:
    s, b, referrals, c = await _referral_ready(h, 15_000)
    with raises(InsufficientFunds) as caught:
        await referrals.request_withdrawal(s, c.id, "card", 20_000, key(s))
    error = caught.value
    assert isinstance(error, InsufficientFunds) and error.shortfall_kop == 5_000
    assert (await referrals.info(s, c.id)).referral_balance_kop == 15_000
    assert await referrals.withdrawal(s, c.id) is None


@contract("Referrals")
async def withdrawal_holds_and_cancel_releases(h: Harness) -> None:
    s, b, referrals, c = await _referral_ready(h, 50_000)
    request_key = key(s)
    request = await referrals.request_withdrawal(s, c.id, "card", 20_000, request_key)
    assert (request.status, request.amount_kop, request.method) == ("pending", 20_000, "card")
    assert request.details_hint.endswith("1111")
    assert (await referrals.request_withdrawal(s, c.id, "card", 20_000, request_key)).id == (
        request.id
    )
    assert (await referrals.info(s, c.id)).referral_balance_kop == 30_000
    with raises(Conflict):
        await referrals.request_withdrawal(s, c.id, "card", 10_000, key(s))
    shown = await referrals.withdrawal(s, c.id)
    assert shown is not None and shown.id == request.id
    cancel_key = key(s)
    cancelled = await referrals.cancel_withdrawal(s, c.id, request.id, cancel_key)
    assert cancelled.status == "cancelled" and cancelled.id == request.id
    assert (await referrals.info(s, c.id)).referral_balance_kop == 50_000
    again = await referrals.cancel_withdrawal(s, c.id, request.id, cancel_key)
    assert again.status == "cancelled"
    with raises(Stale):
        await referrals.cancel_withdrawal(s, c.id, request.id, key(s))
    assert (await referrals.info(s, c.id)).referral_balance_kop == 50_000


@contract("Referrals")
async def withdrawal_of_another_customer_is_not_found(h: Harness) -> None:
    s, b, referrals, c = await _referral_ready(h, 50_000)
    other = await h.new_shop()
    intruder = await customer(h, s)
    request = await referrals.request_withdrawal(s, c.id, "card", 20_000, key(s))
    with raises(NotFound):
        await referrals.cancel_withdrawal(s, intruder.id, request.id, key(s))
    other_referrals = h.backends(other).referrals
    assert other_referrals is not None
    with raises(NotFound):
        await other_referrals.cancel_withdrawal(other, c.id, request.id, key(other))
    with raises(NotFound):
        await other_referrals.info(other, c.id)
    still = await referrals.withdrawal(s, c.id)
    assert still is not None and still.status == "pending"


@contract("Referrals")
async def concurrent_withdrawals_hold_once(h: Harness) -> None:
    s, b, referrals, c = await _referral_ready(h, 50_000)
    results = await asyncio.gather(
        referrals.request_withdrawal(s, c.id, "card", 20_000, key(s)),
        referrals.request_withdrawal(s, c.id, "card", 20_000, key(s)),
        return_exceptions=True,
    )
    made = [r for r in results if isinstance(r, WithdrawalRequest)]
    assert len(made) == 1, results
    assert all(isinstance(r, Conflict) for r in results if r not in made), results
    assert (await referrals.info(s, c.id)).referral_balance_kop == 30_000


@contract("Referrals")
async def withdrawal_needs_saved_details_and_the_minimum(h: Harness) -> None:
    s, b, referrals, c = await _referral_ready(h, 50_000)
    with raises(InvalidInput):
        await referrals.request_withdrawal(s, c.id, "sbp", 20_000, key(s))
    with raises(InvalidInput):
        await referrals.request_withdrawal(s, c.id, "card", 5_000, key(s))
    assert await referrals.withdrawal(s, c.id) is None
    assert (await referrals.info(s, c.id)).referral_balance_kop == 50_000


@contract("Referrals")
async def only_enabled_methods_take_details(h: Harness) -> None:
    s, b, referrals, c = await _referral_ready(h, 0)
    await h.store_raw_setting(s, "referrals.withdrawal.methods", "card")
    with raises(InvalidInput) as refused:
        await referrals.save_payout_details(s, c.id, "sbp", "+7 999 000-00-00 Example Bank")
    assert refused.value.code == "withdrawal_method_disabled"
    assert [hint.method for hint in await referrals.payout_details(s, c.id)] == ["card"]


@contract("Referrals")
async def leftovers_stay_withdrawable_with_withdrawal_off(h: Harness) -> None:
    s, b, referrals, c = await _referral_ready(h, 50_000)
    await h.store_raw_setting(s, "referrals.withdrawal.enabled", False)
    info = await referrals.info(s, c.id)
    assert info.payout == "bonus" and info.referral_balance_kop == 50_000
    request = await referrals.request_withdrawal(s, c.id, "card", 20_000, key(s))
    assert request.status == "pending"
    assert (await referrals.info(s, c.id)).referral_balance_kop == 30_000
