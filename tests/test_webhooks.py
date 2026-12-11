import pytest
from helpers import signed_payment

from shop_bot.db import commerce
from shop_bot.db.repositories import get_user
from shop_bot.db.session import connect
from shop_bot.db.subscriptions import get_user_keys
from shop_bot.integrations.payments.common import PaymentError
from shop_bot.services import orders, subscriptions
from shop_bot.services.payments import accept_webhook


async def test_authenticated_webhook_replay(customer, remote, payment_provider):
    order = orders.create_order(customer, 1, "new", 0, payment_provider)
    data, raw, signature = signed_payment(payment_provider, order["id"])
    await accept_webhook(payment_provider, data, raw, signature)
    await accept_webhook(payment_provider, data, raw, signature)
    assert commerce.get_order(order["id"])["status"] == "paid"
    await subscriptions.recover_payments()
    await accept_webhook(payment_provider, data, raw, signature)
    await subscriptions.recover_payments()
    assert len(get_user_keys(customer)) == 1
    assert get_user(customer)["total_spent"] == 100


async def test_forged_and_underpaid_webhooks_do_not_confirm(customer, payment_provider):
    order = orders.create_order(customer, 1, "new", 0, payment_provider)
    data, raw, signature = signed_payment(payment_provider, order["id"])
    if payment_provider == "heleket":
        data["sign"] = "forged"
    with pytest.raises(PaymentError):
        await accept_webhook(payment_provider, data, raw, "forged")
    data, raw, signature = signed_payment(payment_provider, order["id"], amount="0.01")
    from shop_bot.core.exceptions import ServiceError

    with pytest.raises(ServiceError):
        await accept_webhook(payment_provider, data, raw, signature)
    assert commerce.get_order(order["id"])["status"] == "pending"


async def test_failed_remote_keeps_durable_paid_state(customer, remote, payment_provider):
    order = orders.create_order(customer, 1, "new", 0, payment_provider)
    args = signed_payment(payment_provider, order["id"])
    remote.fail_writes = True
    await accept_webhook(payment_provider, *args)
    assert commerce.get_order(order["id"])["status"] == "paid"
    await subscriptions.recover_payments()
    assert commerce.get_order(order["id"])["status"] == "failed"
    remote.fail_writes = False
    with connect() as conn:
        conn.execute("UPDATE payments SET next_attempt=0")
    await subscriptions.recover_payments()
    assert commerce.get_order(order["id"])["status"] == "fulfilled"


async def test_webhook_before_invoice_saved_and_late_creation_failure(
    customer, remote, payment_provider
):
    order = orders.create_order(customer, 1, "new", 0, payment_provider)
    commerce.claim_invoice(order["id"])
    await accept_webhook(payment_provider, *signed_payment(payment_provider, order["id"]))
    commerce.set_payment_state(order["id"], "invoice_unknown", "late-failure")
    assert commerce.get_order(order["id"])["status"] == "paid"
    await subscriptions.recover_payments()
    commerce.set_payment_state(order["id"], "invoice_failed", "late-failure")
    assert commerce.get_order(order["id"])["status"] == "fulfilled"
