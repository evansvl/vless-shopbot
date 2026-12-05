"""Production readiness regressions: notifications."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage
from helpers import FakeBot
from test_subscriptions import paid_order

from shop_bot.bot.notifications import deliver_pending
from shop_bot.db import notifications
from shop_bot.db.session import connect
from shop_bot.db.subscriptions import get_user_keys
from shop_bot.services import subscriptions


async def test_outbox_lost_ack_is_never_retried(customer, remote):
    await subscriptions.fulfill(paid_order(customer))
    bot = FakeBot(RuntimeError("accepted but acknowledgement lost"))
    await deliver_pending(bot)
    notifications.recover_interrupted()
    await deliver_pending(bot)
    assert bot.calls == 1
    with connect() as conn:
        assert conn.execute("SELECT status FROM notifications").fetchone()[0] == "uncertain"


@pytest.mark.parametrize("after_send", [False, True])
async def test_outbox_process_death_before_local_ack(customer, remote, monkeypatch, after_send):
    await subscriptions.fulfill(paid_order(customer))
    bot = FakeBot()
    if after_send:
        original = notifications.finish

        def crash(*args, **kwargs):
            raise asyncio.CancelledError

        monkeypatch.setattr(notifications, "finish", crash)
        with pytest.raises(asyncio.CancelledError):
            await deliver_pending(bot)
        monkeypatch.setattr(notifications, "finish", original)
    else:
        row = notifications.pending()[0]
        assert notifications.claim(row["id"], bot.id)
    notifications.recover_interrupted()
    await deliver_pending(bot)
    assert bot.calls == int(after_send)
    assert not notifications.pending()


async def test_outbox_explicit_rate_rejection_can_retry(customer, remote):
    await subscriptions.fulfill(paid_order(customer))
    bot = FakeBot(
        TelegramRetryAfter(
            method=SendMessage(chat_id=100, text="x"), message="retry", retry_after=0
        )
    )
    await deliver_pending(bot)
    assert len(notifications.pending()) == 1
    bot.failure = None
    await deliver_pending(bot)
    await deliver_pending(bot)
    assert bot.calls == 2
    with connect() as conn:
        row = conn.execute("SELECT status,message_id FROM notifications").fetchone()
        assert tuple(row) == ("sent", 55)


@pytest.mark.parametrize("payload", [{}, [], "invalid"])
async def test_poison_notification_does_not_block_valid_delivery(customer, remote, payload):
    notifications.enqueue("bad", customer, payload)
    await subscriptions.fulfill(paid_order(customer))
    bot = FakeBot()
    await deliver_pending(bot)
    assert bot.calls == 1
    assert not notifications.pending()


def test_notification_claim_is_atomic(customer):
    notifications.enqueue("one", customer, {})
    row = notifications.pending()[0]
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda _: notifications.claim(row["id"], 123456), range(24)))
    assert len([c for c in claims if c]) == 1


async def test_notification_worker_runs_while_provisioning_is_stalled(monkeypatch):
    from shop_bot.services import scheduler

    delivered = asyncio.Event()

    async def stalled():
        await asyncio.Event().wait()

    async def deliver(bot):
        delivered.set()

    monkeypatch.setattr(scheduler, "recover_payments", stalled)
    monkeypatch.setattr(scheduler, "deliver_pending", deliver)
    task = asyncio.create_task(
        scheduler.run_scheduler(SimpleNamespace(get_bot_instance=lambda: object()))
    )
    try:
        await asyncio.wait_for(delivered.wait(), 2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_corrupt_expiry_does_not_block_other_notifications(customer, remote):
    from shop_bot.services.notifications import queue_expiry_notifications

    await subscriptions.fulfill(paid_order(customer))
    with connect() as conn:
        conn.execute("UPDATE subscriptions SET expiry_date='broken'")
    queue_expiry_notifications()
    # Rendering fails this event explicitly; a valid subsequent event is still deliverable.
    bot = FakeBot()
    await deliver_pending(bot)
    assert not notifications.pending()


async def test_expiry_notice_is_discarded_after_renewal(customer, remote):
    await subscriptions.fulfill(paid_order(customer))
    key = get_user_keys(customer)[0]
    notifications.enqueue(
        "stale",
        customer,
        dict(kind="expiry", key_id=key["key_id"], hours=24, expiry=key["expiry_date"]),
    )
    await subscriptions.fulfill(paid_order(customer, "extend", key["key_id"]))
    bot = FakeBot()
    await deliver_pending(bot)
    assert bot.calls == 2  # Only the two purchase events, without stale expiry warning.
    with connect() as conn:
        assert (
            conn.execute("SELECT status FROM notifications WHERE dedupe_key='stale'").fetchone()[0]
            == "failed"
        )


async def test_late_expiry_notice_and_orphan_admin_notice(customer, remote):
    from datetime import timedelta

    from shop_bot.core.time import utcnow

    await subscriptions.fulfill(paid_order(customer))
    key = get_user_keys(customer)[0]
    expiry = (utcnow() + timedelta(hours=2)).isoformat()
    with connect() as conn:
        conn.execute("UPDATE subscriptions SET expiry_date=?", (expiry,))
    notifications.enqueue(
        "too-late", customer, dict(kind="expiry", key_id=key["key_id"], hours=72, expiry=expiry)
    )
    notifications.enqueue(
        "admin-orphan",
        999,
        dict(
            kind="admin_purchase",
            key_id=999,
            username="user",
            user_id=customer,
            plan_name="Month",
            amount=100,
            provider="cryptobot",
        ),
    )
    bot = FakeBot()
    await deliver_pending(bot)
    assert bot.calls == 2
    assert not notifications.pending()
