"""Standalone referrals in the engine's tables (row 2.6), beyond the port contracts."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import fakeredis
import pytest
from sqlalchemy import func, select

from shop_bot.standalone.payments import StandalonePayments
from shop_bot.standalone.payout_crypto import payout_cipher
from shop_bot.standalone.referrals import StandaloneReferrals
from vless_shopbot_core.errors import Conflict
from vless_shopbot_core.models import MessageRef
from vless_shopbot_core.testing.contracts._support import (
    buy,
    customer,
    key,
    new_quote,
    open_payment,
    withdraw,
)
from vless_shopbot_infrastructure.accounts import Accounts
from vless_shopbot_infrastructure.db import (
    Account,
    Audit,
    Ledger,
    MergeProof,
    PaymentRefundEvent,
    PayoutDetail,
    ReferralLedger,
    WithdrawalRequest,
    now,
)
from vless_shopbot_infrastructure.referrals import earned_total
from vless_shopbot_infrastructure.security import digest

CARD = "4111 1111 1111 1111"
NOTICE = MessageRef(chat_id=1, message_id=1)


@pytest.fixture
async def shop(standalone_harness):
    scope = await standalone_harness.new_shop()
    return standalone_harness, scope, standalone_harness.shop(scope)


async def test_payout_details_are_stored_encrypted_and_opened_with_an_audit(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    await b.referrals.save_payout_details(s, c.id, "card", CARD)
    with raw.db.transaction() as session:
        row = session.scalar(select(PayoutDetail))
        sealed, hint = row.details_enc, row.details_hint
    assert b"4111" not in sealed and hint == "•••• 1111"
    assert sealed.startswith(b"v1:")
    assert payout_cipher(raw.ctx.secrets_key).open(sealed, [int(c.id)], "card") == CARD
    await h.credit_referral(s, c.id, 50_000)
    request = await withdraw(b.referrals, s, c.id, "card", 20_000, key(s))
    ports = StandaloneReferrals(raw.ctx)
    assert await ports.reveal(s, request.id, "owner") == CARD
    with raw.db.transaction() as session:
        assert session.get(WithdrawalRequest, request.id).details_enc == sealed
        opened = session.scalar(select(Audit).where(Audit.action == "payout_details_opened"))
        assert opened.target == request.id and CARD not in str(opened.details)


@pytest.mark.parametrize(
    ("secret", "code"), [(None, "secrets_key_missing"), ("x", "secrets_key_invalid")]
)
async def test_saving_details_needs_the_installation_key(shop, secret, code):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    raw.ctx.secrets_key = secret
    with pytest.raises(Conflict) as raised:
        await b.referrals.save_payout_details(s, c.id, "card", CARD)
    assert raised.value.code == code
    assert await b.referrals.payout_details(s, c.id) == []


async def test_the_owner_and_the_customer_are_told_about_a_request(shop):
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    await b.referrals.save_payout_details(s, c.id, "card", CARD)
    await h.credit_referral(s, c.id, 50_000)
    request = await withdraw(b.referrals, s, c.id, "card", 20_000, key(s))
    await h.decide_withdrawal(s, request.id, "reject", "Реквизиты не подходят")
    sent = await h.sent(s)
    assert [m.text for m in sent if m.to == "owner"] == ["withdrawal_requested"]
    told = [m.text for m in sent if m.to == c.id]
    assert len(told) == 1 and "Реквизиты не подходят" in told[0] and "200,00 ₽" in told[0]
    with raw.db.transaction() as session:
        row = session.get(WithdrawalRequest, request.id)
        assert (row.status, row.decided_by, row.reason) == (
            "rejected",
            "owner",
            "Реквизиты не подходят",
        )


async def test_a_payment_recorded_by_the_old_recovery_accrues_by_levels(shop):
    h, s, raw = shop
    await h.store_raw_setting(s, "referrals.withdrawal.enabled", False)
    b = h.backends(s)
    referrer = await customer(h, s)
    invited = await customer(h, s, start=f"ref_{referrer.ref_code}")
    payment = await open_payment(b, s, invited, await new_quote(b, s, invited.id))
    await b.merchant.request_invoice(s, payment.id, NOTICE)
    await h.provider_paid(s, payment.id)
    transport = StandalonePayments(raw.ctx).transport()
    await asyncio.to_thread(transport._recover_one, payment.id)  # the provider says paid
    await asyncio.to_thread(transport._recover_one, payment.id)  # the next tick fulfils it
    await asyncio.to_thread(transport.fulfill, payment.id)  # a repeat accrues nothing
    reward = (payment.amount_kop or 0) * 10 // 100  # level 1 of the standard shop: 10 %
    assert (await b.balance.account(s, referrer.id)).bonus_balance_kop == reward
    with raw.db.transaction() as session:
        rows = session.scalars(select(Ledger).where(Ledger.account_id == int(referrer.id))).all()
        assert [(r.kind, r.payment_id, r.level) for r in rows] == [("referral", payment.id, 1)]
        assert earned_total(session, int(referrer.id)) == Decimal(reward) / 100


async def test_a_stars_refund_through_billing_records_the_event_once(shop):
    h, s, raw = shop
    b = h.backends(s)
    referrer = await customer(h, s)
    invited = await customer(h, s, start=f"ref_{referrer.ref_code}")
    payment, _ = await buy(h, s, invited, "stars")
    charge = f"stxExampleCharge{payment.id}"
    info = await b.referrals.info(s, referrer.id)
    assert info.referral_balance_kop > 0
    for _ in range(2):
        await b.payments.mark_refunded(s, payment.id, charge)
    assert (await b.referrals.info(s, referrer.id)).referral_balance_kop == 0
    with raw.db.transaction() as session:
        events = session.scalars(
            select(PaymentRefundEvent.ref).where(PaymentRefundEvent.payment_id == payment.id)
        ).all()
        reversals = session.scalar(
            select(func.count()).where(
                ReferralLedger.payment_id == payment.id, ReferralLedger.kind == "reversal"
            )
        )
    assert len(events) == 1 and reversals == 1  # ref: the operation id of `Billing.refund`
    found = await b.payments.for_payer(s, payment.id, invited.tg_user_id)
    assert found.status == "refunded"


async def test_a_replayed_event_that_reversed_nothing_reverses_nothing_later(shop):
    """The event row, not the journal, tells a repeat (spec 4.14): a refund so small that every
    level's share rounds down to zero writes no reversal, and its replay after a larger refund
    must not count again and reverse «the rest» of the payment."""
    h, s, raw = shop
    b = h.backends(s)
    top = await customer(h, s)
    referrer = await customer(h, s, start=f"ref_{top.ref_code}")
    payer = await customer(h, s, start=f"ref_{referrer.ref_code}")
    payment, _ = await buy(h, s, payer)
    amount = payment.amount_kop or 0
    ports = StandalonePayments(raw.ctx)

    async def balances() -> tuple[int, ...]:
        found = [await b.referrals.info(s, who.id) for who in (referrer, top)]
        return tuple(info.referral_balance_kop for info in found)

    accrued = await balances()
    await ports.provider_event(s, payment.id, "refund", "re_example_tiny", 1)
    assert await balances() == accrued, "a share below one kopeck reverses nothing"
    await ports.provider_event(s, payment.id, "refund", "re_example_most", amount - 2)
    after = await balances()
    assert after == tuple(reward - reward * (amount - 2) // amount for reward in accrued)
    await ports.provider_event(s, payment.id, "refund", "re_example_tiny", 1)
    assert await balances() == after, "the replay is not a new event"
    with raw.db.transaction() as session:
        refs = session.scalars(
            select(PaymentRefundEvent.ref).where(PaymentRefundEvent.payment_id == payment.id)
        ).all()
    assert sorted(refs) == ["re_example_most", "re_example_tiny"]


async def test_details_saved_before_an_account_merge_still_open(shop):
    """Sealed values are bound to the customer; after a merge the absorbed account's id opens
    them through `Alias`, for an old request and for a new one made from the moved details."""
    h, s, raw = shop
    b = h.backends(s)
    c = await customer(h, s)
    await b.referrals.save_payout_details(s, c.id, "card", CARD)
    await h.credit_referral(s, c.id, 50_000)
    before = await withdraw(b.referrals, s, c.id, "card", 20_000, key(s))
    with raw.db.transaction() as session:
        email = Account(email="example-merge@example.test")
        session.add(email)
        session.flush()
        survivor = email.id
        session.add(
            MergeProof(
                id="proof",
                source_id=survivor,
                target_id=int(c.id),
                secret_hash=digest("test-secret"),
                expires_at=now() + timedelta(minutes=5),
            )
        )
    accounts = Accounts(raw.db, SimpleNamespace(redis=fakeredis.FakeRedis()), SimpleNamespace())
    await asyncio.to_thread(accounts.confirm_telegram_link, int(c.id), "proof.test-secret")
    with raw.db.transaction() as session:
        assert session.get(Account, int(c.id)) is None
        assert session.get(WithdrawalRequest, before.id).account_id == survivor
    ports = StandaloneReferrals(raw.ctx)
    assert await ports.reveal(s, before.id, "owner") == CARD
    await h.decide_withdrawal(s, before.id, "paid")
    after = await withdraw(b.referrals, s, str(survivor), "card", 20_000, key(s))
    assert await ports.reveal(s, after.id, "owner") == CARD
