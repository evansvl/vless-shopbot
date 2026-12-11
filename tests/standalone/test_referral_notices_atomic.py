"""Withdrawal notices are queued in the same transaction as the change (row 3.11, spec 4.14).

The contracts break the `Outbox` port the bot uses, but the standalone referrals queue their
notices through the outbox's `queue_*_in`, inside their own transaction. Here that call
fails: the request, its journal and the notices must stay as they were, and a retry must
send exactly one notice.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from vless_shopbot_core.testing.contracts._support import customer, key, withdraw
from vless_shopbot_infrastructure.db import ReferralLedger

from .test_referral_races import CARD, referral


class OutboxDown(RuntimeError):
    pass


@pytest.fixture
async def shop(standalone_harness):
    scope = await standalone_harness.new_shop()
    return standalone_harness, scope, standalone_harness.shop(scope)


async def ready(h, s):
    b = h.backends(s)
    c = await customer(h, s)
    await b.referrals.save_payout_details(s, c.id, "card", CARD)
    await h.credit_referral(s, c.id, 50_000)
    return b, c


def break_queue(monkeypatch, raw, name: str) -> None:
    def down(*args, **kwargs):
        raise OutboxDown(name)

    monkeypatch.setattr(raw.ctx.port("outbox"), name, down)


def journal(raw, customer_id: str) -> list[str]:
    with raw.db.transaction() as session:
        return list(
            session.scalars(
                select(ReferralLedger.kind)
                .where(ReferralLedger.account_id == int(customer_id))
                .order_by(ReferralLedger.id)
            )
        )


async def owner_events(h, s, kind: str) -> int:
    return sum(1 for m in await h.sent(s) if m.to == "owner" and m.text == kind)


async def customer_notices(h, s, customer_id: str) -> int:
    sent = await h.sent(s)
    return sum(
        1 for m in sent if m.to == customer_id and m.request_key.startswith("withdrawal_decided:")
    )


async def test_a_request_without_its_owner_notice_is_not_made(shop, monkeypatch):
    h, s, raw = shop
    b, c = await ready(h, s)
    before = journal(raw, c.id)
    request_key = key(s)
    with monkeypatch.context() as patch:
        break_queue(patch, raw, "queue_owner_in")
        with pytest.raises(OutboxDown):
            await withdraw(b.referrals, s, c.id, "card", 20_000, request_key)
    assert await b.referrals.withdrawal(s, c.id) is None
    assert journal(raw, c.id) == before and referral(raw, c.id) == 50_000
    await withdraw(b.referrals, s, c.id, "card", 20_000, request_key)
    assert referral(raw, c.id) == 30_000
    assert await owner_events(h, s, "withdrawal_requested") == 1


async def test_a_cancel_without_its_owner_notice_is_not_made(shop, monkeypatch):
    h, s, raw = shop
    b, c = await ready(h, s)
    request = await withdraw(b.referrals, s, c.id, "card", 20_000, key(s))
    before = journal(raw, c.id)
    cancel_key = key(s)
    with monkeypatch.context() as patch:
        break_queue(patch, raw, "queue_owner_in")
        with pytest.raises(OutboxDown):
            await b.referrals.cancel_withdrawal(s, c.id, request.id, cancel_key)
    assert (await b.referrals.withdrawal(s, c.id)).status == "pending"
    assert journal(raw, c.id) == before and referral(raw, c.id) == 30_000
    await b.referrals.cancel_withdrawal(s, c.id, request.id, cancel_key)
    assert referral(raw, c.id) == 50_000
    assert await owner_events(h, s, "withdrawal_cancelled") == 1


@pytest.mark.parametrize(("action", "after"), [("paid", 30_000), ("reject", 50_000)])
async def test_a_decision_without_its_customer_notice_is_not_made(shop, monkeypatch, action, after):
    h, s, raw = shop
    b, c = await ready(h, s)
    request = await withdraw(b.referrals, s, c.id, "card", 20_000, key(s))
    before = journal(raw, c.id)
    with monkeypatch.context() as patch:
        break_queue(patch, raw, "queue_customer_in")
        with pytest.raises(OutboxDown):
            await h.decide_withdrawal(s, request.id, action, "Пример")
    assert (await b.referrals.withdrawal(s, c.id)).status == "pending"
    assert journal(raw, c.id) == before and referral(raw, c.id) == 30_000
    assert await customer_notices(h, s, c.id) == 0
    await h.decide_withdrawal(s, request.id, action, "Пример")
    await h.decide_withdrawal(s, request.id, action, "Пример")
    assert referral(raw, c.id) == after
    assert await customer_notices(h, s, c.id) == 1
