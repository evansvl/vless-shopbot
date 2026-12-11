"""Row 3.8, commit 4a: linking a Telegram account to an email account, on the engine directly.

The old tests drove `/link <proof>` and «Объединить аккаунты» of the old bot
(port_reference/test_shared_backend); the core bot has no such screen and the engine stays
(design of row 3.8, Q6), so its rules are checked on `vless_shopbot_infrastructure.accounts.Accounts`:
an exact pair moves the single subscription and the proof works once; with a subscription on
both sides the link is refused and nothing moves.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import fakeredis
import pytest
from sqlalchemy import select

from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.accounts import Accounts
from vless_shopbot_infrastructure.db import Account, Product, now, take_subscription_seq
from vless_shopbot_infrastructure.db import Subscription as SubscriptionRow

TELEGRAM = 800_000_501


async def linked_pair(standalone_harness, *, email_sub: bool, telegram_sub: bool):
    scope = await standalone_harness.new_shop()
    db = standalone_harness.shop(scope).db
    with db.transaction() as session:
        telegram = Account(telegram_id=TELEGRAM, created_at=now())
        email = Account(email=uuid4().hex + "@example.test", email_verified=True)
        session.add_all([telegram, email])
        session.flush()
        product = session.scalars(select(Product.id)).first()
        for account, wanted in ((email, email_sub), (telegram, telegram_sub)):
            if not wanted:
                continue
            values = dict(
                id=str(9_007_199_254_740_000 + account.id),
                account_id=account.id,
                product_id=product,
                name="Подписка",
                status="active",
                expires_at=now() + timedelta(days=30),
                connection_url=f"https://vpn.example.test/sub/{account.id}",
            )
            if hasattr(SubscriptionRow, "seq"):
                values["seq"] = take_subscription_seq(session, account.id)
            session.add(SubscriptionRow(**values))
        ids = (telegram.id, email.id)
    accounts = Accounts(db, SimpleNamespace(redis=fakeredis.FakeRedis()), SimpleNamespace())
    return db, accounts, ids


def subscriptions(db, account_id):
    with db.transaction() as session:
        return list(
            session.scalars(
                select(SubscriptionRow.id).where(SubscriptionRow.account_id == account_id)
            )
        )


def telegram_owner(db):
    with db.transaction() as session:
        return session.scalar(select(Account.id).where(Account.telegram_id == TELEGRAM))


async def test_an_exact_pair_moves_the_single_subscription_and_the_proof_works_once(
    standalone_harness,
):
    db, accounts, (telegram_id, email_id) = await linked_pair(
        standalone_harness, email_sub=True, telegram_sub=False
    )
    [own] = subscriptions(db, email_id)
    challenge = accounts.request_link(email_id, str(TELEGRAM), now())
    await asyncio.to_thread(accounts.confirm_telegram_link, telegram_id, challenge["proof"])
    # The email account now answers for the Telegram id and keeps its one subscription.
    assert telegram_owner(db) == email_id
    assert subscriptions(db, email_id) == [own]
    with pytest.raises(DomainError) as replay:
        accounts.confirm_telegram_link(email_id, challenge["proof"])
    assert replay.value.code == "link_invalid"
    with pytest.raises(DomainError):
        accounts.confirm_telegram_link(telegram_id, challenge["proof"])
    assert telegram_owner(db) == email_id


async def test_a_pair_with_a_subscription_on_both_sides_is_refused_and_keeps_both(
    standalone_harness,
):
    db, accounts, (telegram_id, email_id) = await linked_pair(
        standalone_harness, email_sub=True, telegram_sub=True
    )
    before = (subscriptions(db, telegram_id), subscriptions(db, email_id))
    challenge = accounts.request_link(email_id, str(TELEGRAM), now())
    with pytest.raises(DomainError) as refused:
        await asyncio.to_thread(accounts.confirm_telegram_link, telegram_id, challenge["proof"])
    assert refused.value.code == "subscription_merge_review"
    assert "У обоих аккаунтов есть подписка" in refused.value.message
    assert telegram_owner(db) == telegram_id
    assert (subscriptions(db, telegram_id), subscriptions(db, email_id)) == before
    assert all(len(found) == 1 for found in before)


async def test_a_forged_or_foreign_proof_links_nothing(standalone_harness):
    db, accounts, (telegram_id, email_id) = await linked_pair(
        standalone_harness, email_sub=True, telegram_sub=False
    )
    challenge = accounts.request_link(email_id, str(TELEGRAM), now())
    pid, _ = challenge["proof"].split(".", 1)
    for proof in (f"{pid}.forged-secret", "no-dot", challenge["proof"] + "x"):
        with pytest.raises(DomainError):
            accounts.confirm_telegram_link(telegram_id, proof)
    with pytest.raises(DomainError):  # the proof names the Telegram account, not another one
        accounts.confirm_telegram_link(email_id, challenge["proof"])
    assert telegram_owner(db) == telegram_id
