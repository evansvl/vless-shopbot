"""Contracts of the money rules of spec 4.13 and 4.14 (plan row 1.7).

Referral accruals by levels, their proportional reversal, restore after a won dispute and manual
review of a dispute after a win; bonuses on orders; «top up and pay»; topup reversals; the
welcome discount and «first purchase». Expected amounts are computed here from what the ports
show (level percents, quote lines, payment amounts), so the contracts hold for any prices.
"""

from __future__ import annotations

import asyncio
import math
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from ...errors import (
    Conflict,
    DomainError,
    InsufficientFunds,
    InvalidInput,
    NotFound,
    Stale,
    TemporaryFailure,
)
from ...models import Customer, Payment, Promo, Quote, QuoteRequest, ShopScope, TopupRequest
from ...money.stars import MAX_INVOICE_STARS
from ...operations import OperationFilter
from ...ports import Backends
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
    withdraw,
)
from .harness import Harness

CARD = "4111 1111 1111 1111"
OTHER_CARD = "5555 5555 5555 4444"  # another Luhn-valid test number
SAME_END_CARD = "5555 5555 0000 1111"  # a Luhn-valid test number ending as CARD
LEFT_KOP = 100_000  # what stays on a balance after paying an order, whatever the order costs


def half_up(value: Decimal) -> int:
    """Kopecks rounded half up, the one rounding of a quote total (spec 3.3)."""
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def share(amount_kop: int, percent: Decimal) -> int:
    """A level reward or a discount: the percent of the amount, rounded down to the kopeck."""
    return int(Decimal(amount_kop) * percent / 100)


async def _shop(h: Harness, *, balance: bool = False, withdrawal: bool = True):
    s = await h.new_shop()
    if balance:
        await h.store_raw_setting(s, "balance.enabled", True)
    if not withdrawal:
        await h.store_raw_setting(s, "referrals.withdrawal.enabled", False)
    return s, h.backends(s)


async def _chain(h: Harness, s: ShopScope, size: int) -> list[Customer]:
    """Customers where each one was invited by the one before (spec 4.14 levels)."""
    people = [await customer(h, s)]
    while len(people) < size:
        people.append(await customer(h, s, start=f"ref_{people[-1].ref_code}"))
    return people


async def _percents(b: Backends, s: ShopScope, c: Customer) -> list[Decimal]:
    assert b.referrals is not None
    return [level.percent for level in (await b.referrals.info(s, c.id)).levels]


async def _referral(b: Backends, s: ShopScope, c: Customer) -> int:
    assert b.referrals is not None
    return (await b.referrals.info(s, c.id)).referral_balance_kop


async def _topup(
    b: Backends,
    s: ShopScope,
    c: Customer,
    amount: int,
    *,
    then_pay: str | None = None,
    settle: bool = True,
) -> Payment:
    request = TopupRequest(
        request_key=key(s), amount_kop=amount, method="merchant", then_pay_quote_id=then_pay
    )
    payment = await b.balance.topup(s, c.id, request)
    if settle:
        await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    return payment


async def _status(b: Backends, s: ShopScope, c: Customer, payment_id: str) -> str:
    payment = await b.payments.for_payer(s, payment_id, c.tg_user_id or 0)
    assert payment is not None
    return payment.status


async def _assert_manual_review(h: Harness, s: ShopScope, payment_id: str, ref: str) -> None:
    """The event sits in the operations queue for the owner (spec 4.14, plan 3.5)."""
    queue = h.operations(s)
    assert queue is not None, "a dispute after a win goes to the operations queue"
    records = queue.list(OperationFilter(kinds=("payment_event",))).records
    reviews = [r for r in records if r.state == "manual_review"]
    assert len(reviews) == 1, records
    shown = " ".join((reviews[0].id, *(value for _, value in reviews[0].details)))
    assert payment_id in shown and ref in shown, shown


# Referrals: accruals


@contract("Referrals")
async def rewards_accrue_by_levels_up_the_chain(h: Harness) -> None:
    s, b = await _shop(h)
    await capability(h, s, "referrals")
    top, second, first, payer = await _chain(h, s, 4)
    payment, _ = await buy(h, s, payer)
    amount = payment.amount_kop or 0
    percents = await _percents(b, s, top)
    assert len(percents) == 3, "the standard shop has three referral levels"
    for index, who in enumerate((first, second, top)):
        expected = share(amount, percents[index])
        assert expected > 0
        assert await _referral(b, s, who) == expected, (index, who.id)
        assert b.referrals is not None
        levels = (await b.referrals.info(s, who.id)).levels
        assert levels[index].earned_kop == expected
        assert all(lv.earned_kop == 0 for i, lv in enumerate(levels) if i != index)
    assert await _referral(b, s, payer) == 0


@contract("Referrals")
async def rewards_go_to_bonuses_with_withdrawal_off(h: Harness) -> None:
    s, b = await _shop(h, withdrawal=False)
    await capability(h, s, "referrals")
    referrer, invited = await _chain(h, s, 2)
    payment, _ = await buy(h, s, invited)
    reward = share(payment.amount_kop or 0, (await _percents(b, s, referrer))[0])
    assert reward > 0
    assert (await b.balance.account(s, referrer.id)).bonus_balance_kop == reward
    assert await _referral(b, s, referrer) == 0
    newest = (await b.balance.history(s, referrer.id)).entries[0]
    assert (newest.account, newest.kind, newest.amount_kop) == ("bonus", "referral", reward)
    assert newest.payment_id == payment.id


@contract("Referrals")
async def a_balance_payment_accrues_nothing_again(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    await capability(h, s, "referrals")
    referrer, invited = await _chain(h, s, 2)
    await _topup(b, s, invited, 100_000)
    reward = share(100_000, (await _percents(b, s, referrer))[0])
    assert await _referral(b, s, referrer) == reward, "a topup accrues"
    await b.balance.pay(s, invited.id, (await new_quote(b, s, invited.id)).id, key(s))
    assert await _referral(b, s, referrer) == reward


# Referrals: refunds and disputes


@contract("Payments")
async def stars_refund_reverses_every_level(h: Harness) -> None:
    s, b = await _shop(h)
    await capability(h, s, "referrals")
    top, referrer, payer = await _chain(h, s, 3)
    quote = await new_quote(b, s, payer.id, method="stars")
    assert quote.total_stars is not None, "a stars quote prices the order in stars"
    payment = await open_payment(b, s, payer, quote, "stars")
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    percents = await _percents(b, s, top)
    for index, who in enumerate((referrer, top)):
        expected = share(quote.total_kop, percents[index])
        # spec 4.5: a stars order counts in rubles, price_stars at the team's rate
        assert expected > 0 and await _referral(b, s, who) == expected, "stars count in rubles"
    refunded = await b.payments.mark_refunded(s, payment.id, f"stxExampleCharge{payment.id}")
    assert refunded.status == "refunded"
    assert b.referrals is not None
    for who in (referrer, top):
        info = await b.referrals.info(s, who.id)
        assert info.referral_balance_kop == 0 and all(lv.earned_kop == 0 for lv in info.levels)


@contract("Referrals")
async def partial_refund_reverses_in_proportion(h: Harness) -> None:
    s, b = await _shop(h)
    await capability(h, s, "referrals")
    referrer, invited = await _chain(h, s, 2)
    payment, _ = await buy(h, s, invited)
    amount = payment.amount_kop or 0
    reward = share(amount, (await _percents(b, s, referrer))[0])
    assert await _referral(b, s, referrer) == reward
    part = amount // 3
    await h.provider_event(s, payment.id, "refund", "re_example_1", part)
    assert await _referral(b, s, referrer) == reward - reward * part // amount
    assert await _status(b, s, invited, payment.id) == "succeeded"
    await h.provider_event(s, payment.id, "refund", "re_example_2", amount - part)
    assert await _referral(b, s, referrer) == 0, "the last refund reverses exactly what is left"
    assert await _status(b, s, invited, payment.id) == "refunded"


@contract("Referrals")
async def a_repeated_refund_event_writes_nothing(h: Harness) -> None:
    s, b = await _shop(h)
    await capability(h, s, "referrals")
    referrer, invited = await _chain(h, s, 2)
    payment, _ = await buy(h, s, invited)
    part = (payment.amount_kop or 0) // 2
    await h.provider_event(s, payment.id, "refund", "re_example_1", part)
    after = await _referral(b, s, referrer)
    await h.provider_event(s, payment.id, "refund", "re_example_1", part)
    assert await _referral(b, s, referrer) == after
    assert await _status(b, s, invited, payment.id) == "succeeded"


@contract("Referrals")
async def a_won_dispute_restores_the_rewards(h: Harness) -> None:
    s, b = await _shop(h)
    await capability(h, s, "referrals")
    referrer, invited = await _chain(h, s, 2)
    payment, _ = await buy(h, s, invited)
    amount = payment.amount_kop or 0
    reward = await _referral(b, s, referrer)
    assert reward > 0
    await h.provider_event(s, payment.id, "dispute", "dp_example_1", amount)
    assert await _referral(b, s, referrer) == 0
    assert await _status(b, s, invited, payment.id) == "charged_back"
    await h.provider_event(s, payment.id, "dispute_won", "dp_example_1", amount)
    assert await _referral(b, s, referrer) == reward
    assert await _status(b, s, invited, payment.id) == "succeeded"
    await h.provider_event(s, payment.id, "dispute_won", "dp_example_1", amount)
    assert await _referral(b, s, referrer) == reward


@contract("Referrals")
async def a_dispute_after_a_win_goes_to_manual_review(h: Harness) -> None:
    s, b = await _shop(h)
    await capability(h, s, "referrals")
    referrer, invited = await _chain(h, s, 2)
    payment, _ = await buy(h, s, invited)
    amount = payment.amount_kop or 0
    reward = await _referral(b, s, referrer)
    await h.provider_event(s, payment.id, "dispute", "dp_example_1", amount)
    await h.provider_event(s, payment.id, "dispute_won", "dp_example_1", amount)
    await h.provider_event(s, payment.id, "dispute", "dp_example_1", amount)
    assert await _referral(b, s, referrer) == reward, "nothing is written"
    assert await _status(b, s, invited, payment.id) == "succeeded"
    await _assert_manual_review(h, s, payment.id, "dp_example_1")


@contract("Referrals")
async def an_annulment_and_a_refund_reverse_once(h: Harness) -> None:
    s, b = await _shop(h)
    await capability(h, s, "referrals")
    referrer, invited = await _chain(h, s, 2)
    payment, _ = await buy(h, s, invited)
    assert await _referral(b, s, referrer) > 0
    await h.annul_referral(s, payment.id, referrer.id, 1, "Нарушение правил программы")
    assert await _referral(b, s, referrer) == 0
    await h.provider_event(s, payment.id, "refund", "re_example_1", payment.amount_kop or 0)
    assert await _referral(b, s, referrer) == 0
    assert b.referrals is not None
    assert (await b.referrals.info(s, referrer.id)).levels[0].earned_kop == 0


# Referrals: withdrawal decided by the owner


async def _withdrawal_ready(h: Harness, credit: int):
    s, b = await _shop(h)
    await capability(h, s, "referrals")
    assert b.referrals is not None
    c = await customer(h, s)
    await b.referrals.save_payout_details(s, c.id, "card", CARD)
    await h.credit_referral(s, c.id, credit)
    return s, b, b.referrals, c


@contract("Referrals")
async def withdrawal_decisions_leave_pending_once(h: Harness) -> None:
    s, b, referrals, c = await _withdrawal_ready(h, 50_000)
    request = await withdraw(referrals, s, c.id, "card", 20_000, key(s))
    results = await asyncio.gather(
        h.decide_withdrawal(s, request.id, "paid"),
        referrals.cancel_withdrawal(s, c.id, request.id, key(s)),
        return_exceptions=True,
    )
    failed = [r for r in results if isinstance(r, BaseException)]
    assert len(failed) == 1 and isinstance(failed[0], Stale), results
    shown = await referrals.withdrawal(s, c.id)
    assert shown is not None and shown.status in ("paid", "cancelled")
    expected = 30_000 if shown.status == "paid" else 50_000
    assert await _referral(b, s, c) == expected
    with raises(Stale):
        await h.decide_withdrawal(s, request.id, "reject", "Повторное решение")
    assert await _referral(b, s, c) == expected


@contract("Referrals")
async def a_rejected_withdrawal_releases_the_hold(h: Harness) -> None:
    s, b, referrals, c = await _withdrawal_ready(h, 50_000)
    request = await withdraw(referrals, s, c.id, "card", 20_000, key(s))
    assert await _referral(b, s, c) == 30_000
    await h.decide_withdrawal(s, request.id, "reject", "Реквизиты не подходят")
    shown = await referrals.withdrawal(s, c.id)
    assert shown is not None and shown.status == "rejected" and shown.reason
    assert await _referral(b, s, c) == 50_000


async def _owner_events(h: Harness, s: ShopScope, kind: str) -> list[str]:
    return [m.request_key for m in await h.sent(s) if m.to == "owner" and m.text == kind]


async def _told(h: Harness, s: ShopScope, c: Customer) -> list[str]:
    return [m.text for m in await h.sent(s) if m.to == c.id]


@contract("Referrals")
async def a_new_withdrawal_tells_the_owner_once(h: Harness) -> None:
    """The owner hears of each new request once: not of a repeat, not of a refusal (spec 4.14)."""
    s, b, referrals, c = await _withdrawal_ready(h, 50_000)
    with raises(InvalidInput):
        await withdraw(referrals, s, c.id, "card", 1, key(s))
    assert await _owner_events(h, s, "withdrawal_requested") == [], "a refused request"
    request_key = key(s)
    await withdraw(referrals, s, c.id, "card", 20_000, request_key)
    await withdraw(referrals, s, c.id, "card", 20_000, request_key)
    with raises(Conflict):
        await withdraw(referrals, s, c.id, "card", 10_000, key(s))
    assert len(await _owner_events(h, s, "withdrawal_requested")) == 1


@contract("Referrals")
async def a_withdrawal_decision_tells_the_customer_once(h: Harness) -> None:
    """«Выплачено» and «Отказ» reach the customer with the amount; their own cancel does not."""
    s, b, referrals, c = await _withdrawal_ready(h, 50_000)
    first = await withdraw(referrals, s, c.id, "card", 20_000, key(s))
    await h.decide_withdrawal(s, first.id, "paid")
    told = await _told(h, s, c)
    assert len(told) == 1 and "200,00 ₽" in told[0]
    second = await withdraw(referrals, s, c.id, "card", 10_000, key(s))
    await h.decide_withdrawal(s, second.id, "reject", "Карта другого человека")
    told = await _told(h, s, c)
    assert len(told) == 2 and "Карта другого человека" in told[1] and "100,00 ₽" in told[1]
    third = await withdraw(referrals, s, c.id, "card", 10_000, key(s))
    await referrals.cancel_withdrawal(s, c.id, third.id, key(s))
    with raises(Stale):
        await h.decide_withdrawal(s, third.id, "paid")
    assert len(await _told(h, s, c)) == 2, "the customer's own cancel or a stale decision"


@contract("Referrals")
async def a_lost_decision_notice_is_sent_on_retry(h: Harness) -> None:
    """A decision whose notice failed is retried by the owner: one transition, one notice."""
    s, b, referrals, c = await _withdrawal_ready(h, 50_000)
    request = await withdraw(referrals, s, c.id, "card", 20_000, key(s))
    await h.fail_next(s, "to_customer")
    try:
        await h.decide_withdrawal(s, request.id, "paid")
    except TemporaryFailure:
        pass
    await h.decide_withdrawal(s, request.id, "paid")
    shown = await referrals.withdrawal(s, c.id)
    assert shown is not None and shown.status == "paid"
    assert await _referral(b, s, c) == 30_000
    assert len(await _told(h, s, c)) == 1, "the retried decision tells the customer"


@contract("Referrals")
async def a_repeated_decision_tells_nothing_new(h: Harness) -> None:
    """The same decision again changes nothing; another reason for a rejection is stale."""
    s, b, referrals, c = await _withdrawal_ready(h, 50_000)
    first = await withdraw(referrals, s, c.id, "card", 20_000, key(s))
    await h.decide_withdrawal(s, first.id, "paid")
    await h.decide_withdrawal(s, first.id, "paid")
    await h.advance(timedelta(seconds=1))  # `withdrawal` shows the latest request by time
    second = await withdraw(referrals, s, c.id, "card", 10_000, key(s))
    await h.decide_withdrawal(s, second.id, "reject", "Карта другого человека")
    await h.decide_withdrawal(s, second.id, "reject", "Карта другого человека")
    with raises(Stale):
        await h.decide_withdrawal(s, second.id, "reject", "Другая причина")
    assert await _referral(b, s, c) == 30_000
    assert len(await _told(h, s, c)) == 2, "a repeated decision told the customer again"
    shown = await referrals.withdrawal(s, c.id)
    assert shown is not None and shown.reason == "Карта другого человека"


@contract("Referrals")
async def an_old_cancel_leaves_the_next_request(h: Harness) -> None:
    """Cancelling a request cancelled before leaves the next one in work (row 3.11)."""
    s, b, referrals, c = await _withdrawal_ready(h, 50_000)
    first = await withdraw(referrals, s, c.id, "card", 20_000, key(s))
    await referrals.cancel_withdrawal(s, c.id, first.id, key(s))
    second = await withdraw(referrals, s, c.id, "card", 10_000, key(s))
    with raises(Stale) as stale:
        await referrals.cancel_withdrawal(s, c.id, first.id, key(s))
    assert stale.value.code == "withdrawal_cancelled", "a cancel is told from a decision"
    shown = await referrals.withdrawal(s, c.id)
    assert shown is not None and shown.id == second.id and shown.status == "pending"
    assert await _referral(b, s, c) == 40_000


@contract("Referrals")
async def a_cancelled_withdrawal_tells_the_owner(h: Harness) -> None:
    """The owner hears of the customer's cancel, so a cancelled request is not paid by hand."""
    s, b, referrals, c = await _withdrawal_ready(h, 50_000)
    request = await withdraw(referrals, s, c.id, "card", 20_000, key(s))
    cancel_key = key(s)
    await referrals.cancel_withdrawal(s, c.id, request.id, cancel_key)
    await referrals.cancel_withdrawal(s, c.id, request.id, cancel_key)
    assert len(await _owner_events(h, s, "withdrawal_cancelled")) == 1


@contract("Referrals")
async def withdrawal_refuses_details_changed_since_confirm(h: Harness) -> None:
    """The request goes only to the account the customer was shown (row 3.11, spec 4.14)."""
    s, b, referrals, c = await _withdrawal_ready(h, 50_000)
    [shown] = await referrals.payout_details(s, c.id)
    # Another card with the same last digits, saved within the same second: neither the hint
    # nor a time cut to seconds tells the two apart, only the exact `updated_at`.
    await referrals.save_payout_details(s, c.id, "card", SAME_END_CARD)
    [now] = await referrals.payout_details(s, c.id)
    assert now.hint == shown.hint and now.updated_at != shown.updated_at
    with raises(Conflict) as refused:
        await referrals.request_withdrawal(s, c.id, "card", 20_000, shown.updated_at, key(s))
    assert refused.value.code == "payout_details_changed"
    assert await referrals.withdrawal(s, c.id) is None
    assert await _referral(b, s, c) == 50_000
    request = await referrals.request_withdrawal(s, c.id, "card", 20_000, now.updated_at, key(s))
    assert request.details_hint == now.hint


@contract("Referrals")
async def a_repeated_request_gives_the_first_after_new_details(h: Harness) -> None:
    """A repeat by key returns the first request before any check, new details included."""
    s, b, referrals, c = await _withdrawal_ready(h, 50_000)
    [shown] = await referrals.payout_details(s, c.id)
    request_key = key(s)
    first = await referrals.request_withdrawal(
        s, c.id, "card", 20_000, shown.updated_at, request_key
    )
    await referrals.save_payout_details(s, c.id, "card", OTHER_CARD)
    try:
        again = await referrals.request_withdrawal(
            s, c.id, "card", 20_000, shown.updated_at, request_key
        )
    except Conflict as error:
        raise AssertionError(f"the repeat was checked again: {error.code}") from error
    assert again.id == first.id, "the repeat made another request"
    assert await _referral(b, s, c) == 30_000


@contract("Referrals")
async def the_referral_balance_follows_every_operation(h: Harness) -> None:
    s, b, referrals, c = await _withdrawal_ready(h, 50_000)
    invited = await customer(h, s, start=f"ref_{c.ref_code}")
    request = await withdraw(referrals, s, c.id, "card", 20_000, key(s))
    await h.decide_withdrawal(s, request.id, "reject", "Реквизиты не подходят")
    payment, _ = await buy(h, s, invited)
    amount = payment.amount_kop or 0
    reward = share(amount, (await _percents(b, s, c))[0])
    part = amount // 4
    await h.provider_event(s, payment.id, "refund", "re_example_1", part)
    second = await withdraw(referrals, s, c.id, "card", 10_000, key(s))
    await h.decide_withdrawal(s, second.id, "paid")
    expected = 50_000 + reward - reward * part // amount - 10_000
    assert await _referral(b, s, c) == expected


# Bonuses on orders (spec 4.5)


@contract("Payments")
async def bonuses_are_reserved_released_and_spent_late(h: Harness) -> None:
    s, b = await _shop(h, withdrawal=False)
    await capability(h, s, "bonuses")
    referrer, invited = await _chain(h, s, 2)
    await buy(h, s, invited)
    bonus = (await b.balance.account(s, referrer.id)).bonus_balance_kop
    assert bonus > 0
    quote = await new_quote(b, s, referrer.id, use_bonus=True)
    assert 0 < quote.bonus_kop <= bonus
    first = await open_payment(b, s, referrer, quote)
    assert (await b.balance.account(s, referrer.id)).bonus_balance_kop == bonus - quote.bonus_kop
    await h.cancel_payment(s, first.id)
    assert (await b.balance.account(s, referrer.id)).bonus_balance_kop == bonus
    again = await new_quote(b, s, referrer.id, use_bonus=True)
    await open_payment(b, s, referrer, again)
    left = bonus - again.bonus_kop
    await b.payments.settle(s, first.id, fact(first, b.clock.now()))
    after = (await b.balance.account(s, referrer.id)).bonus_balance_kop
    assert after == left - quote.bonus_kop, "a late success spends the reserve again"
    if after < 0:
        assert (await new_quote(b, s, referrer.id, use_bonus=True)).bonus_kop == 0


@contract("Payments")
async def redeem_pays_an_order_covered_by_bonuses(h: Harness) -> None:
    s, b = await _shop(h, balance=True, withdrawal=False)
    await capability(h, s, "bonuses")
    referrer, invited = await _chain(h, s, 2)
    price = (await new_quote(b, s, referrer.id, method="balance")).total_kop
    first_level = (await _percents(b, s, referrer))[0]
    # enough topups of the invited customer that the level-1 reward covers the whole price
    await _topup(b, s, invited, math.ceil(Decimal(price) * 100 / first_level) + 100)
    bonus = (await b.balance.account(s, referrer.id)).bonus_balance_kop
    assert bonus >= price
    quote = await new_quote(b, s, referrer.id, use_bonus=True, method="balance")
    assert quote.total_kop == 0 and 0 < quote.bonus_kop <= bonus
    request_key = key(s)
    settled = await b.payments.redeem(s, referrer.id, quote.id, request_key)
    assert settled.payment_id is not None and settled.subscription_id is not None
    assert (await b.payments.redeem(s, referrer.id, quote.id, request_key)) == settled
    # Spec 3.3, 8.6: an order paid by bonuses records the terms edition as any paid order.
    legal = await b.legal.current(s)
    payment = await b.payments.for_payer(s, settled.payment_id, referrer.tg_user_id)
    assert payment is not None and legal is not None
    edition = (payment.terms.kind, payment.terms.id, payment.terms.version)
    assert edition == (legal.terms.kind, legal.terms.id, legal.terms.version), payment.terms
    account = await b.balance.account(s, referrer.id)
    assert account.bonus_balance_kop == bonus - quote.bonus_kop and account.balance_kop == 0
    assert len(await b.subscriptions.list(s, referrer.id)) == 1


@contract("Payments")
async def with_the_balance_on_no_order_gets_an_invoice(h: Harness) -> None:
    s, b = await _shop(h)
    c = await customer(h, s)
    _, bought = await buy(h, s, c)
    sub_id = bought.subscription_id
    assert sub_id is not None
    await h.store_raw_setting(s, "balance.enabled", True)
    sub = await b.subscriptions.get(s, c.id, sub_id)
    assert sub is not None
    renew_option = (await b.catalog.tariffs(s, c.id, "renew", sub_id))[0].options[0]
    higher = [
        t
        for t in await b.catalog.tariffs(s, c.id, "change", sub_id)
        if t.tier_level > (await b.catalog.tariffs(s, c.id, "renew", sub_id))[0].tier_level
    ]
    requests = [
        QuoteRequest(purpose="renew", option_id=renew_option.id, subscription_id=sub_id),
        QuoteRequest(purpose="extra_devices", subscription_id=sub_id, extra_devices=1),
    ]
    if higher:
        requests.append(
            QuoteRequest(purpose="change", tariff_id=higher[0].id, subscription_id=sub_id)
        )
    for request in requests:
        quote = await b.catalog.quote(s, c.id, request)
        with raises(Conflict) as caught:
            await open_payment(b, s, c, quote)
        assert getattr(caught.value, "code", None) == "balance_only", request.purpose


async def _priciest_stars_order(h: Harness, s: ShopScope, c: Customer) -> QuoteRequest:
    """The new order with the most stars: each period with the most devices it sells."""
    b = h.backends(s)
    extras = "extra_devices" in await b.catalog.capabilities(s)
    found: tuple[int, QuoteRequest] | None = None
    for tariff in await b.catalog.tariffs(s, c.id, "new", None):
        terms = tariff.devices
        sells = extras and not terms.unlimited and terms.extra_price_kop is not None
        top = min(terms.max_devices or 100, 100)  # no ceiling: the general limit of 100
        extra = top - terms.included if sells else 0
        for option in tariff.options:
            request = QuoteRequest(
                purpose="new",
                option_id=option.id,
                tariff_id=tariff.id,
                extra_devices=extra,
                method="stars",
            )
            stars = (await b.catalog.quote(s, c.id, request)).total_stars or 0
            if found is None or stars > found[0]:
                found = (stars, request)
    assert found is not None, "the standard shop sells new subscriptions"
    return found[1]


async def _quote_at_rate(h: Harness, s: ShopScope, c: Customer, request, micro: int) -> Quote:
    """The quote with the stars rate set to `micro` millionths of a ruble a star."""
    await h.store_raw_setting(s, "payments.stars_rate", str(Decimal(micro) / 1_000_000))
    return await h.backends(s).catalog.quote(s, c.id, request)


@contract("Payments")
async def a_stars_order_fits_one_telegram_invoice(h: Harness) -> None:
    """Telegram takes at most `MAX_INVOICE_STARS` stars in one invoice: `open` refuses a larger
    order before creating anything (`Conflict` stars_invoice_limit); up to the cap it opens.

    The rate is searched so the order lands next to the cap: the smallest rate step that
    brings it to the cap or below, and the step before it that leaves it above."""
    s, b = await _shop(h)
    c = await customer(h, s)
    await h.store_raw_setting(s, "payments.stars_rate", "0.01")  # the lowest rate allowed
    request = await _priciest_stars_order(h, s, c)

    async def stars_at(micro: int) -> int:
        stars = (await _quote_at_rate(h, s, c, request, micro)).total_stars
        assert stars is not None, "a stars quote prices the order in stars"
        return stars

    above, below = 10_000, 20_000  # in millionths of a ruble: 0.01 and 0.02 ₽ a star
    assert await stars_at(above) > MAX_INVOICE_STARS, "the standard shop has an order of 1 000 ₽"
    while await stars_at(below) > MAX_INVOICE_STARS:
        above, below = below, below * 2
    while below - above > 1:
        middle = (above + below) // 2
        if await stars_at(middle) > MAX_INVOICE_STARS:
            above = middle
        else:
            below = middle
    over = await _quote_at_rate(h, s, c, request, above)
    with raises(Conflict) as caught:
        await open_payment(b, s, c, over, "stars")
    assert getattr(caught.value, "code", None) == "stars_invoice_limit", caught.value
    fits = await _quote_at_rate(h, s, c, request, below)
    assert fits.total_stars is not None and fits.total_stars <= MAX_INVOICE_STARS
    try:
        payment = await open_payment(b, s, c, fits, "stars")
    except DomainError as error:
        raise AssertionError(f"an order up to the cap was refused: {error!r}") from error
    assert payment.amount_stars == fits.total_stars, "an order up to the cap gets its invoice"


# Balance: «top up and pay» (spec 4.13)


@contract("Balance")
async def topup_and_pay_pays_the_order_on_success(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id)
    topup = await _topup(b, s, c, quote.total_kop, then_pay=quote.id)
    assert topup.then_pay_quote_id == quote.id
    assert len(await b.subscriptions.list(s, c.id)) == 1
    assert (await b.balance.account(s, c.id)).balance_kop == 0
    kinds = [e.kind for e in (await b.balance.history(s, c.id)).entries]
    assert kinds == ["charge", "topup"], kinds


@contract("Balance")
async def a_new_topup_and_pay_cancels_the_previous_one(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    c = await customer(h, s)
    first_quote = await new_quote(b, s, c.id)
    first = await _topup(b, s, c, first_quote.total_kop, then_pay=first_quote.id, settle=False)
    second_quote = await new_quote(b, s, c.id)
    second = await _topup(b, s, c, second_quote.total_kop, then_pay=second_quote.id, settle=False)
    assert await _status(b, s, c, first.id) == "cancelled"
    assert await _status(b, s, c, second.id) == "pending"
    await b.payments.settle(s, first.id, fact(first, b.clock.now()))
    assert (await b.balance.account(s, c.id)).balance_kop == first_quote.total_kop
    assert await b.subscriptions.list(s, c.id) == [], "a late success keeps the money"


@contract("Balance")
async def then_paid_names_only_the_order_its_topup_paid(h: Harness) -> None:
    """Spec 4.13 `then_pay:<id>`: the bot asks the port which order a topup paid, never guesses
    from the history; a kept topup names none, even after another order paid from its money."""
    s, b = await _shop(h, balance=True)
    c = await customer(h, s)
    first_quote = await new_quote(b, s, c.id)
    first = await _topup(b, s, c, first_quote.total_kop, then_pay=first_quote.id, settle=False)
    assert await b.balance.then_paid(s, c.id, first.id) is None, "pending"
    second_quote = await new_quote(b, s, c.id)
    second = await _topup(b, s, c, second_quote.total_kop, then_pay=second_quote.id, settle=False)
    await b.payments.settle(s, second.id, fact(second, b.clock.now()))
    await b.payments.settle(s, first.id, fact(first, b.clock.now()))  # late: money kept
    paid = await b.balance.then_paid(s, c.id, second.id)
    assert paid is not None and paid.method == "balance" and paid.status == "succeeded"
    assert paid.kind == "purchase" and paid.amount_kop == second_quote.total_kop
    assert await b.balance.then_paid(s, c.id, first.id) is None, "kept"
    other = await b.balance.pay(s, c.id, (await new_quote(b, s, c.id)).id, key(s))
    assert other.payment_id != paid.id
    assert await b.balance.then_paid(s, c.id, first.id) is None, "another order is not its"
    assert (await b.balance.then_paid(s, c.id, second.id)) == paid
    plain = await _topup(b, s, c, 10_000)
    assert await b.balance.then_paid(s, c.id, plain.id) is None
    stranger = await customer(h, s, 909)
    with raises(NotFound):
        await b.balance.then_paid(s, stranger.id, second.id)
    with raises(NotFound):
        await b.balance.then_paid(s, c.id, other.payment_id or "")


@contract("Balance")
async def a_balance_payment_cancels_pending_topup_and_pay(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    c = await customer(h, s)
    await _topup(b, s, c, 100_000)
    waiting_quote = await new_quote(b, s, c.id)
    waiting = await _topup(b, s, c, 20_000, then_pay=waiting_quote.id, settle=False)
    quote = await new_quote(b, s, c.id)
    await b.balance.pay(s, c.id, quote.id, key(s))
    assert await _status(b, s, c, waiting.id) == "cancelled"
    await b.payments.settle(s, waiting.id, fact(waiting, b.clock.now()))
    assert len(await b.subscriptions.list(s, c.id)) == 1, "no second order"
    assert (await b.balance.account(s, c.id)).balance_kop == 100_000 - quote.total_kop + 20_000


@contract("Balance")
async def bonuses_on_a_balance_payment_follow_the_cap(h: Harness) -> None:
    s, b = await _shop(h, balance=True, withdrawal=False)
    await capability(h, s, "bonuses")
    referrer, invited = await _chain(h, s, 2)
    await _topup(b, s, invited, 100_000)
    bonus = (await b.balance.account(s, referrer.id)).bonus_balance_kop
    assert bonus > 0
    await h.store_raw_setting(s, "referrals.bonus_cap", "5")
    price = (await new_quote(b, s, referrer.id, method="balance")).total_kop
    await _topup(b, s, referrer, price + LEFT_KOP)
    quote = await new_quote(b, s, referrer.id, use_bonus=True, method="balance")
    cap = share(quote.total_kop + quote.bonus_kop, Decimal(5))
    assert quote.bonus_kop == min(bonus, cap) and quote.bonus_kop > 0
    await h.advance(timedelta(minutes=1))
    await b.balance.pay(s, referrer.id, quote.id, key(s))
    account = await b.balance.account(s, referrer.id)
    assert account.balance_kop == price + LEFT_KOP - quote.total_kop
    assert account.bonus_balance_kop == bonus - quote.bonus_kop
    kinds = [(e.account, e.kind) for e in (await b.balance.history(s, referrer.id)).entries[:2]]
    assert kinds == [("balance", "charge"), ("bonus", "spend")], kinds


# Balance: refunds and disputes of a topup (spec 4.13)


@contract("Balance")
async def a_topup_reversal_is_capped_by_the_balance(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id)
    credit = quote.total_kop + LEFT_KOP
    topup = await _topup(b, s, c, credit)
    await b.balance.pay(s, c.id, quote.id, key(s))
    assert (await b.balance.account(s, c.id)).balance_kop == LEFT_KOP
    await h.provider_event(s, topup.id, "refund", "re_example_t1", 30_000)
    assert (await b.balance.account(s, c.id)).balance_kop == LEFT_KOP - 30_000
    await h.provider_event(s, topup.id, "refund", "re_example_t1", 30_000)
    assert (await b.balance.account(s, c.id)).balance_kop == LEFT_KOP - 30_000, "a repeat"
    await h.provider_event(s, topup.id, "refund", "re_example_t2", credit - 30_000)
    assert (await b.balance.account(s, c.id)).balance_kop == 0, "never below zero"
    reversals = [e for e in (await b.balance.history(s, c.id)).entries if e.kind == "reversal"]
    assert sorted(e.amount_kop for e in reversals) == [-(LEFT_KOP - 30_000), -30_000]


@contract("Balance")
async def a_won_topup_dispute_gives_the_balance_back(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    c = await customer(h, s)
    topup = await _topup(b, s, c, 100_000)
    quote = await new_quote(b, s, c.id)
    await b.balance.pay(s, c.id, quote.id, key(s))
    left = 100_000 - quote.total_kop
    await h.provider_event(s, topup.id, "dispute", "dp_example_t", 100_000)
    assert (await b.balance.account(s, c.id)).balance_kop == 0
    await h.provider_event(s, topup.id, "dispute_won", "dp_example_t", 100_000)
    assert (await b.balance.account(s, c.id)).balance_kop == left
    await h.provider_event(s, topup.id, "dispute", "dp_example_t", 100_000)
    assert (await b.balance.account(s, c.id)).balance_kop == left, "manual review writes nothing"
    await _assert_manual_review(h, s, topup.id, "dp_example_t")


@contract("Balance")
async def history_interleaves_bonus_entries(h: Harness) -> None:
    s, b = await _shop(h, balance=True, withdrawal=False)
    await capability(h, s, "bonuses")
    referrer, invited = await _chain(h, s, 2)
    await _topup(b, s, referrer, 50_000)
    await h.advance(timedelta(minutes=1))
    await _topup(b, s, invited, 100_000)
    entries = (await b.balance.history(s, referrer.id)).entries
    assert [(e.account, e.kind) for e in entries] == [("bonus", "referral"), ("balance", "topup")]
    assert entries[0].created_at >= entries[1].created_at


# Balance: topups (spec 4.13)


@contract("Balance")
async def topup_minimum_by_link_and_one_star(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    c = await customer(h, s)
    with raises(InvalidInput):
        await b.balance.topup(
            s, c.id, TopupRequest(request_key=key(s), amount_kop=5_000, method="merchant")
        )
    stars = await b.balance.topup(
        s, c.id, TopupRequest(request_key=key(s), amount_kop=100, method="stars")
    )
    assert stars.amount_stars is not None and stars.amount_stars >= 1
    await b.payments.settle(s, stars.id, fact(stars, b.clock.now()))
    assert (await b.balance.account(s, c.id)).balance_kop >= 100


@contract("Balance")
async def a_stars_topup_fits_one_telegram_invoice(h: Harness) -> None:
    """One Telegram invoice asks at most `MAX_INVOICE_STARS` stars: a larger stars topup is
    refused (`InvalidInput` topup_stars_limit), a topup of exactly the cap is opened."""
    s, b = await _shop(h, balance=True)
    c = await customer(h, s)
    await h.store_raw_setting(s, "payments.stars_rate", "1")  # 100 kopecks a star
    cap_kop = MAX_INVOICE_STARS * 100
    with raises(InvalidInput) as caught:
        await b.balance.topup(
            s, c.id, TopupRequest(request_key=key(s), amount_kop=cap_kop + 1, method="stars")
        )
    assert getattr(caught.value, "code", None) == "topup_stars_limit", caught.value
    request = TopupRequest(request_key=key(s), amount_kop=cap_kop, method="stars")
    try:
        payment = await b.balance.topup(s, c.id, request)
    except DomainError as error:
        raise AssertionError(f"a topup of the cap was refused: {error!r}") from error
    assert payment.amount_stars == MAX_INVOICE_STARS, "a topup of the cap gets its invoice"


@contract("Balance")
async def a_topup_gets_no_discount_and_no_bonuses(h: Harness) -> None:
    s, b = await _shop(h, balance=True, withdrawal=False)
    referrer, invited = await _chain(h, s, 2)
    payment = await _topup(b, s, invited, 50_000)
    assert payment.amount_kop == 50_000, "no welcome discount on a topup"
    assert (await b.balance.account(s, invited.id)).balance_kop == 50_000
    bonus = (await b.balance.account(s, referrer.id)).bonus_balance_kop
    if b.promos is not None:
        await h.add_promo(s, Promo(code="EXAMPLE10", reward_type="percent", percent=10))
        await b.promos.activate(s, referrer.id, "EXAMPLE10")
    own = await _topup(b, s, referrer, 30_000)
    assert own.amount_kop == 30_000
    account = await b.balance.account(s, referrer.id)
    assert account.balance_kop == 30_000 and account.bonus_balance_kop == bonus
    if b.promos is not None:
        active = await b.promos.active(s, referrer.id)
        assert active is not None and active.code == "EXAMPLE10", "a topup does not use the code"


# Welcome discount and «first purchase» (spec 4.5, 4.13)


@contract("Catalog")
async def the_welcome_discount_applies_to_a_balance_payment(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    await capability(h, s, "referrals")
    _, invited = await _chain(h, s, 2)
    await _topup(b, s, invited, 100_000)
    percent = (await b.settings.load(s)).settings.referrals.welcome_percent
    quote = await new_quote(b, s, invited.id)
    kinds = [line.kind for line in quote.lines]
    assert kinds.count("welcome") == 1, "topups do not end the first purchase"
    at = kinds.index("welcome")
    before = sum(line.amount_kop for line in quote.lines[:at])
    after = half_up(Decimal(before) * (100 - percent) / 100)  # spec 3.3: only the total rounds
    assert at == len(quote.lines) - 1 and quote.total_kop == after < before
    assert quote.lines[at].amount_kop == after - before, "the line is the difference"
    await b.balance.pay(s, invited.id, quote.id, key(s))
    later = await new_quote(b, s, invited.id)
    assert all(line.kind != "welcome" for line in later.lines), "a balance payment counts"
    assert sum(line.amount_kop for line in later.lines) == later.total_kop


@contract("Promos")
async def first_purchase_codes_ignore_topups_and_count_balance_payments(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    await capability(h, s, "promos")
    assert b.promos is not None
    c = await customer(h, s)
    for code in ("EXAMPLEFIRST1", "EXAMPLEFIRST2"):
        await h.add_promo(
            s, Promo(code=code, reward_type="percent", percent=10, audience="first_purchase")
        )
    await _topup(b, s, c, 100_000)
    await b.promos.activate(s, c.id, "EXAMPLEFIRST1")
    await b.balance.pay(s, c.id, (await new_quote(b, s, c.id)).id, key(s))
    with raises(InvalidInput):
        await b.promos.activate(s, c.id, "EXAMPLEFIRST2")


# Refunds keep what they do not own (spec 4.5, 4.14)


@contract("Payments")
async def refunds_and_disputes_keep_the_bonuses_spent(h: Harness) -> None:
    s, b = await _shop(h, withdrawal=False)
    await capability(h, s, "bonuses")
    referrer, invited = await _chain(h, s, 2)
    await buy(h, s, invited)
    quote = await new_quote(b, s, referrer.id, use_bonus=True)
    assert quote.bonus_kop > 0
    payment = await open_payment(b, s, referrer, quote)
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    spent = (await b.balance.account(s, referrer.id)).bonus_balance_kop
    await h.provider_event(s, payment.id, "refund", "re_example_1", payment.amount_kop or 0)
    assert (await b.balance.account(s, referrer.id)).bonus_balance_kop == spent
    await h.provider_event(s, payment.id, "dispute", "dp_example_1", payment.amount_kop or 0)
    assert (await b.balance.account(s, referrer.id)).bonus_balance_kop == spent


@contract("Referrals")
async def a_reversal_goes_to_the_journal_of_its_accrual(h: Harness) -> None:
    for withdrawal in (True, False):
        s, b = await _shop(h, withdrawal=withdrawal)
        await capability(h, s, "referrals")
        referrer, invited = await _chain(h, s, 2)
        payment, _ = await buy(h, s, invited)
        account = await b.balance.account(s, referrer.id)
        accrued = (await _referral(b, s, referrer), account.bonus_balance_kop)
        assert accrued[0 if withdrawal else 1] > 0 and accrued[1 if withdrawal else 0] == 0
        await h.store_raw_setting(s, "referrals.withdrawal.enabled", not withdrawal)
        await h.provider_event(s, payment.id, "refund", "re_example_1", payment.amount_kop or 0)
        assert await _referral(b, s, referrer) == 0, withdrawal
        assert (await b.balance.account(s, referrer.id)).bonus_balance_kop == 0, withdrawal


@contract("Referrals")
async def a_won_dispute_returns_only_its_share_after_an_annulment(h: Harness) -> None:
    s, b = await _shop(h)
    await capability(h, s, "referrals")
    referrer, invited = await _chain(h, s, 2)
    payment, _ = await buy(h, s, invited)
    amount = payment.amount_kop or 0
    reward = await _referral(b, s, referrer)
    with raises(InvalidInput):
        await h.annul_referral(s, payment.id, referrer.id, 1, " ")
    assert await _referral(b, s, referrer) == reward
    part = amount // 2
    await h.provider_event(s, payment.id, "dispute", "dp_example_1", part)
    taken = reward * part // amount
    assert await _referral(b, s, referrer) == reward - taken
    await h.annul_referral(s, payment.id, referrer.id, 1, "Нарушение правил программы")
    assert await _referral(b, s, referrer) == 0
    await h.provider_event(s, payment.id, "dispute_won", "dp_example_1", part)
    assert await _referral(b, s, referrer) == taken, "only what the dispute took comes back"
    await h.annul_referral(s, payment.id, referrer.id, 1, "Нарушение правил программы")
    assert await _referral(b, s, referrer) == 0, "the returned money can be annulled again"


# Topup refunds as the owner sees them (spec 4.13)


@contract("Balance")
async def a_replayed_refund_that_took_nothing_takes_nothing_later(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id)
    topup = await _topup(b, s, c, quote.total_kop)
    await b.balance.pay(s, c.id, quote.id, key(s))
    assert (await b.balance.account(s, c.id)).balance_kop == 0
    await h.provider_event(s, topup.id, "refund", "re_example_1", 10_000)
    assert (await b.balance.account(s, c.id)).balance_kop == 0
    assert await h.topup_shortfall(s, topup.id) == 10_000
    await _topup(b, s, c, 50_000)
    await h.provider_event(s, topup.id, "refund", "re_example_1", 10_000)
    assert (await b.balance.account(s, c.id)).balance_kop == 50_000, "the event was recorded"
    assert all(e.kind != "reversal" for e in (await b.balance.history(s, c.id)).entries)


@contract("Balance")
async def topup_reversals_and_shortfall_never_exceed_the_credit(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id)
    credit = quote.total_kop + LEFT_KOP
    topup = await _topup(b, s, c, credit)
    await b.balance.pay(s, c.id, quote.id, key(s))
    await h.provider_event(s, topup.id, "refund", "re_example_1", 30_000)
    assert await h.topup_shortfall(s, topup.id) == 0
    await h.provider_event(s, topup.id, "dispute", "dp_example_1", credit)
    owed = credit - 30_000  # the dispute takes the same money again: the rest is owed once
    taken = min(owed, LEFT_KOP - 30_000)
    assert (await b.balance.account(s, c.id)).balance_kop == LEFT_KOP - 30_000 - taken
    shortfall = await h.topup_shortfall(s, topup.id)
    assert shortfall == owed - taken
    reversed_kop = -sum(
        e.amount_kop for e in (await b.balance.history(s, c.id)).entries if e.kind == "reversal"
    )
    assert reversed_kop + shortfall == credit, "a dispute after a refund owes the rest once"
    await h.provider_event(s, topup.id, "dispute_won", "dp_example_1", credit)
    assert (await b.balance.account(s, c.id)).balance_kop == LEFT_KOP - 30_000
    assert await h.topup_shortfall(s, topup.id) == 0, "the win takes back its shortfall"


@contract("Balance")
async def the_owner_refunds_a_balance_payment_to_the_balance(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    c, other = await customer(h, s), await customer(h, s)
    await _topup(b, s, c, 100_000)
    quote = await new_quote(b, s, c.id)
    settled = await b.balance.pay(s, c.id, quote.id, key(s))
    paid_id = settled.payment_id
    assert paid_id is not None and settled.subscription_id is not None
    after_pay = 100_000 - quote.total_kop
    # spec 4.4: the subscription and its payments move; a refund still goes to who was charged
    await h.reassign_subscription(s, settled.subscription_id, other.id)
    assert await b.subscriptions.get(s, other.id, settled.subscription_id) is not None
    with raises(InvalidInput):
        await h.refund_to_balance(s, paid_id, quote.total_kop + 1, "rf_example_0")
    await h.refund_to_balance(s, paid_id, 5_000, "rf_example_1")
    await h.refund_to_balance(s, paid_id, 5_000, "rf_example_1")
    assert (await b.balance.account(s, c.id)).balance_kop == after_pay + 5_000
    assert (await b.balance.account(s, other.id)).balance_kop == 0
    assert await _status(b, s, c, paid_id) == "succeeded"
    with raises(InvalidInput):
        await h.refund_to_balance(s, paid_id, quote.total_kop - 4_999, "rf_example_2")
    await h.refund_to_balance(s, paid_id, quote.total_kop - 5_000, "rf_example_3")
    assert (await b.balance.account(s, c.id)).balance_kop == 100_000
    assert await _status(b, s, c, paid_id) == "refunded"
    with raises(Conflict):
        await h.refund_to_balance(s, paid_id, 1, "rf_example_4")
    assert (await b.balance.account(s, other.id)).balance_kop == 0


@contract("Balance")
async def an_owner_adjustment_needs_a_comment(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    c = await customer(h, s)
    with raises(InvalidInput):
        await h.adjust_balance(s, c.id, 500, "  ", "adj_example_0")
    await h.adjust_balance(s, c.id, 500, "Компенсация за простой", "adj_example_1")
    assert (await b.balance.account(s, c.id)).balance_kop == 500
    newest = (await b.balance.history(s, c.id)).entries[0]
    assert (newest.kind, newest.amount_kop) == ("adjustment", 500)
    with raises(InsufficientFunds):
        await h.adjust_balance(s, c.id, -501, "Ошибочное начисление", "adj_example_2")
    assert (await b.balance.account(s, c.id)).balance_kop == 500


# «Top up and pay» when the order no longer matches (spec 4.13)


@contract("Balance")
async def topup_and_pay_keeps_the_money_when_sales_close(h: Harness) -> None:
    s, b = await _shop(h, balance=True)
    c = await customer(h, s)
    quote = await new_quote(b, s, c.id)
    topup = await _topup(b, s, c, quote.total_kop, then_pay=quote.id, settle=False)
    await h.close_sales(s)
    await b.payments.settle(s, topup.id, fact(topup, b.clock.now()))
    assert await b.subscriptions.list(s, c.id) == []
    assert (await b.balance.account(s, c.id)).balance_kop == quote.total_kop
    assert [e.kind for e in (await b.balance.history(s, c.id)).entries] == ["topup"]


@contract("Balance")
async def topup_and_pay_keeps_the_money_when_the_price_changes(h: Harness) -> None:
    s, b = await _shop(h, balance=True, withdrawal=False)
    await capability(h, s, "bonuses")
    referrer, invited = await _chain(h, s, 2)
    await _topup(b, s, invited, 100_000)
    quote = await new_quote(b, s, referrer.id, use_bonus=True, method="balance")
    assert quote.bonus_kop > 0
    amount = max(quote.total_kop, 10_000)
    topup = await _topup(b, s, referrer, amount, then_pay=quote.id, settle=False)
    await h.store_raw_setting(s, "referrals.bonus_cap", "0")  # any snapshot bonus now differs
    try:
        await b.payments.settle(s, topup.id, fact(topup, b.clock.now()))
    except DomainError as error:
        raise AssertionError(f"a confirmed topup is recorded, not refused: {error!r}") from error
    assert await b.subscriptions.list(s, referrer.id) == []
    assert (await b.balance.account(s, referrer.id)).balance_kop == amount
    assert all(e.kind != "charge" for e in (await b.balance.history(s, referrer.id)).entries)


# Isolation of money between shops (spec 8.2)


@contract("Balance")
async def money_calls_with_a_foreign_scope_are_not_found(h: Harness) -> None:
    s, b = await _shop(h)
    await capability(h, s, "referrals")
    referrer, invited = await _chain(h, s, 2)
    stars = await open_payment(
        b, s, invited, await new_quote(b, s, invited.id, method="stars"), "stars"
    )
    charge = f"stxExampleCharge{stars.id}"
    await b.payments.settle(s, stars.id, fact(stars, b.clock.now(), charge))
    await h.store_raw_setting(s, "balance.enabled", True)
    await _topup(b, s, referrer, 100_000)
    assert b.referrals is not None
    await b.referrals.save_payout_details(s, referrer.id, "card", CARD)
    await h.credit_referral(s, referrer.id, 50_000)
    request = await withdraw(b.referrals, s, referrer.id, "card", 20_000, key(s))
    quote = await new_quote(b, s, referrer.id)

    other, ob = await _shop(h, balance=True)
    stranger = await customer(h, other)
    assert ob.referrals is not None

    async def snapshot():
        assert b.referrals is not None and ob.referrals is not None
        return (
            await b.balance.account(s, referrer.id),
            await b.balance.history(s, referrer.id),
            await b.referrals.info(s, referrer.id),
            await b.referrals.withdrawal(s, referrer.id),
            await b.payments.for_payer(s, stars.id, invited.tg_user_id or 0),
            await ob.balance.account(other, stranger.id),
            await ob.referrals.info(other, stranger.id),
        )

    before = await snapshot()
    calls = [
        lambda: ob.balance.topup(
            other,
            referrer.id,
            TopupRequest(request_key=key(other), amount_kop=50_000, method="merchant"),
        ),
        lambda: ob.balance.pay(other, referrer.id, quote.id, key(other)),
        lambda: ob.balance.history(other, referrer.id),
        lambda: withdraw(ob.referrals, other, referrer.id, "card", 10_000, key(other)),
        lambda: ob.referrals.payout_details(other, referrer.id),
        lambda: ob.referrals.save_payout_details(other, referrer.id, "card", CARD),
        lambda: ob.payments.mark_refunded(other, stars.id, charge),
        lambda: h.provider_event(other, stars.id, "refund", "re_example_1", 1),
        lambda: h.decide_withdrawal(other, request.id, "paid"),
        lambda: h.annul_referral(other, stars.id, referrer.id, 1, "Нарушение правил программы"),
    ]
    for number, call in enumerate(calls):
        with raises(NotFound):
            await call()
        assert await snapshot() == before, number


# Withdrawal flags for the owner (spec 4.14)


@contract("Referrals")
async def a_withdrawal_flags_a_self_invite(h: Harness) -> None:
    s, b = await _shop(h)
    await capability(h, s, "referrals")
    assert b.referrals is not None
    referrer, invited = await _chain(h, s, 2)
    payment, _ = await buy(h, s, invited)
    await h.set_payer(s, payment.id, referrer.tg_user_id or 0)
    await b.referrals.save_payout_details(s, referrer.id, "card", CARD)
    await h.credit_referral(s, referrer.id, 50_000)
    request = await withdraw(b.referrals, s, referrer.id, "card", 20_000, key(s))
    assert "self_invite" in request.flags, request.flags
    shown = await b.referrals.withdrawal(s, referrer.id)
    assert shown is not None and "self_invite" in shown.flags
