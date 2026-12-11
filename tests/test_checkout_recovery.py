"""Production readiness regressions: checkout."""

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from shop_bot.core.exceptions import ServiceError
from shop_bot.db import commerce
from shop_bot.db.session import connect
from shop_bot.db.settings import update_setting
from shop_bot.integrations.payments import PROVIDERS, cryptobot
from shop_bot.integrations.payments.common import Invoice
from shop_bot.services import orders, payments, subscriptions


async def test_checkout_replay_and_early_webhook_do_not_regress_paid(customer, monkeypatch):
    update_setting("cryptobot_token", "token")
    calls = []

    async def create(order):
        calls.append(order["id"])
        commerce.confirm_payment(order["id"], "cryptobot", "42", 10000, "RUB")
        return Invoice("42", "https://pay.example/invoice")

    monkeypatch.setattr(cryptobot, "create_invoice", create)
    data = dict(plan_id=1, action="new", key_id=0, checkout_key="same-callback")
    assert await payments.checkout(customer, data, "cryptobot") == await payments.checkout(
        customer, data, "cryptobot"
    )
    assert len(calls) == 1
    assert commerce.get_order(calls[0])["status"] == "paid"


async def test_invoice_crash_does_not_create_another_invoice(customer, monkeypatch):
    update_setting("cryptobot_token", "token")
    calls = []

    async def create(order):
        calls.append(order["id"])
        raise asyncio.CancelledError

    monkeypatch.setattr(cryptobot, "create_invoice", create)
    data = dict(plan_id=1, action="new", key_id=0, checkout_key="same-callback")
    with pytest.raises(asyncio.CancelledError):
        await payments.checkout(customer, data, "cryptobot")
    with pytest.raises(ServiceError):
        await payments.checkout(customer, data, "cryptobot")
    assert len(calls) == 1


async def test_concurrent_webhook_threads_commit_once(customer, remote, payment_provider):
    order = orders.create_order(customer, 1, "new", 0, payment_provider)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(
            pool.map(
                lambda _: commerce.confirm_payment(
                    order["id"], payment_provider, "external", 10000, "RUB"
                ),
                range(24),
            )
        )
    assert commerce.get_order(order["id"])["status"] == "paid"
    await subscriptions.recover_payments()
    await subscriptions.recover_payments()
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM transactions").fetchone()[0] == 1
        assert conn.execute("SELECT total_spent FROM users").fetchone()[0] == 100
        assert conn.execute("SELECT count(*) FROM notifications").fetchone()[0] == 1


async def test_duplicate_bot_callback_after_dispatcher_restart_reuses_invoice(
    customer, monkeypatch
):
    from test_bot import setup_bot, update

    update_setting("cryptobot_token", "token")
    calls = []

    async def create(order):
        calls.append(order["id"])
        return Invoice("42", "https://pay.example/invoice")

    monkeypatch.setattr(cryptobot, "create_invoice", create)
    bot, dp, session = await setup_bot()
    for callback in ("buy_new_key", "buy_1_new_0", "skip_email", "pay_cryptobot"):
        await dp.feed_update(bot, update(callback=callback))
    await bot.session.close()
    await dp.storage.close()
    bot, dp, session = await setup_bot()
    await dp.feed_update(bot, update(callback="pay_cryptobot"))
    await bot.session.close()
    assert len(calls) == 1


def test_provider_invoice_cannot_fund_two_orders(customer):
    one = orders.create_order(customer, 1, "new", 0, "cryptobot")
    two = orders.create_order(customer, 1, "new", 0, "cryptobot")
    commerce.confirm_payment(one["id"], "cryptobot", "same", 10000, "RUB")
    with pytest.raises(ServiceError):
        commerce.confirm_payment(two["id"], "cryptobot", "same", 10000, "RUB")
    assert commerce.get_order(two["id"])["status"] == "pending"


def test_mismatched_early_webhook_invoice_is_not_overwritten(customer):
    order = orders.create_order(customer, 1, "new", 0, "cryptobot")
    commerce.confirm_payment(order["id"], "cryptobot", "paid-invoice", 10000, "RUB")
    with pytest.raises(ServiceError):
        commerce.attach_invoice(order["id"], Invoice("other", "https://pay.example"))
    assert commerce.get_order(order["id"])["provider_id"] == "paid-invoice"


async def test_authenticated_webhook_replays_across_threads(customer, remote, payment_provider):
    from helpers import signed_payment

    order = orders.create_order(customer, 1, "new", 0, payment_provider)
    args = signed_payment(payment_provider, order["id"])

    def receive(_):
        asyncio.run(payments.accept_webhook(payment_provider, *args))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(receive, range(24)))
    await subscriptions.recover_payments()
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM transactions").fetchone()[0] == 1


@pytest.mark.parametrize("same_checkout", [False, True])
async def test_checkout_network_calls_do_not_block_other_customers_or_duplicate_invoices(
    customer, monkeypatch, same_checkout, checkout_provider
):
    update_setting("cryptobot_token", "token")
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def create(order):
        calls.append(order["id"])
        started.set()
        await release.wait()
        return Invoice(order["id"], "https://pay.example/" + order["id"])

    monkeypatch.setattr(PROVIDERS[checkout_provider], "create_invoice", create)
    data = dict(plan_id=1, action="new", key_id=0, checkout_key="first")
    first = asyncio.create_task(payments.checkout(customer, data, checkout_provider))
    await asyncio.wait_for(started.wait(), 2)
    other = data if same_checkout else data | {"checkout_key": "second"}
    second = asyncio.create_task(payments.checkout(customer, other, checkout_provider))
    if same_checkout:
        with pytest.raises(ServiceError):
            await second
    else:
        for _ in range(100):
            if len(calls) == 2:
                break
            await asyncio.sleep(0.01)
        assert len(calls) == 2
    release.set()
    await first
    if not same_checkout:
        await second
    else:
        await payments.checkout(customer, data, checkout_provider)
    assert len(calls) == (1 if same_checkout else 2)
