from datetime import timedelta

import pytest

from shop_bot.core.exceptions import ProvisioningError, ServiceError
from shop_bot.core.time import parse_date, utcnow
from shop_bot.db import commerce
from shop_bot.db.repositories import get_user, register_user_if_not_exists
from shop_bot.db.session import connect
from shop_bot.db.subscriptions import get_user_keys
from shop_bot.services import orders
from shop_bot.services import subscriptions as service
from shop_bot.services.subscriptions import runtime


def paid_order(customer, action="new", key_id=0, provider="cryptobot"):
    order = orders.create_order(customer, 1, action, key_id, provider)
    commerce.attach_provider(order["id"], order["id"])
    commerce.confirm_payment(order["id"], provider, order["id"], order["amount_minor"], "RUB")
    return order["id"]


async def test_first_purchase_and_duplicate(customer, remote):
    order = paid_order(customer)
    await service.fulfill(order)
    await service.fulfill(order)
    keys = get_user_keys(customer)
    assert len(keys) == 1
    assert keys[0]["remnawave_user_id"] == 1
    assert keys[0]["local_user_id"] != customer
    assert keys[0]["subscription_url"].startswith("https://")
    assert get_user(customer)["total_spent"] == 100
    assert commerce.get_order(order)["status"] == "fulfilled"
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM transactions").fetchone()[0] == 1


@pytest.mark.parametrize("expired", [True, False])
async def test_renewal(customer, remote, expired):
    await service.fulfill(paid_order(customer))
    key = get_user_keys(customer)[0]
    prior = utcnow() + timedelta(days=-10 if expired else 20)
    remote.users[1]["expireAt"] = prior.isoformat()
    with connect() as conn:
        conn.execute("UPDATE subscriptions SET expiry_date=?", (prior.isoformat(),))
    before = utcnow()
    order = paid_order(customer, "extend", key["key_id"])
    await service.fulfill(order)
    await service.fulfill(order)
    expiry = parse_date(get_user_keys(customer)[0]["expiry_date"])
    assert abs((expiry - (max(prior, before) + timedelta(days=30))).total_seconds()) < 5
    assert len(remote.users) == 1
    # A second, independent renewal can reuse the same remote username.
    await service.fulfill(paid_order(customer, "extend", key["key_id"]))
    assert parse_date(get_user_keys(customer)[0]["expiry_date"]) > expiry + timedelta(days=29)


async def test_failed_provisioning_recovery(customer, remote):
    order = paid_order(customer)
    remote.fail_writes = True
    with pytest.raises(ProvisioningError):
        await service.fulfill(order)
    assert commerce.get_order(order)["status"] == "failed"
    assert get_user(customer)["total_spent"] == 0
    assert get_user_keys(customer) == []
    remote.fail_writes = False
    with connect() as conn:
        conn.execute("UPDATE payments SET next_attempt=0")
    await service.recover_payments()
    assert commerce.get_order(order)["status"] == "fulfilled"


async def test_lost_remote_acknowledgement_does_not_duplicate(customer, remote):
    order = paid_order(customer)
    remote.lose_response = True
    with pytest.raises(ProvisioningError):
        await service.fulfill(order)
    target = remote.users[1]["expireAt"]
    await service.fulfill(order)
    assert len(remote.users) == 1
    assert remote.users[1]["expireAt"] == target


async def test_lost_renewal_acknowledgement(customer, remote):
    await service.fulfill(paid_order(customer))
    key = get_user_keys(customer)[0]
    order = paid_order(customer, "extend", key["key_id"])
    remote.lose_response = True
    with pytest.raises(ProvisioningError):
        await service.fulfill(order)
    target = remote.users[1]["expireAt"]
    await service.fulfill(order)
    assert remote.users[1]["expireAt"] == target


async def test_trial_once_and_retry(customer, remote):
    remote.fail_writes = True
    with pytest.raises(ProvisioningError):
        await service.create_trial(customer)
    assert not get_user(customer)["trial_used"]
    remote.fail_writes = False
    key_id = await service.create_trial(customer)
    assert key_id
    assert get_user(customer)["trial_used"]
    assert get_user(customer)["total_spent"] == 0
    with pytest.raises(ServiceError):
        await service.create_trial(customer)
    assert len(get_user_keys(customer)) == 1


async def test_concurrent_provisioning_is_serialized(customer, remote):
    order = paid_order(customer)
    async with runtime.operation_lock():
        with pytest.raises(ServiceError):
            await service.fulfill(order)
    await service.fulfill(order)


def test_amount_and_ownership_checks(customer):
    order = orders.create_order(customer, 1, "new", 0, "cryptobot")
    commerce.attach_provider(order["id"], "external")
    with pytest.raises(ServiceError):
        commerce.confirm_payment(order["id"], "cryptobot", "external", 1, "RUB")
    assert commerce.get_order(order["id"])["status"] == "pending"
    register_user_if_not_exists(200, "other")
    with pytest.raises(ServiceError):
        orders.create_order(200, 1, "extend", 1, "cryptobot")


async def test_referral_discount_and_reward_are_transactional(customer, remote):
    register_user_if_not_exists(300, "referrer")
    with connect() as conn:
        conn.execute("UPDATE users SET referred_by=300 WHERE telegram_id=?", (customer,))
    order = paid_order(customer)
    assert commerce.get_order(order)["amount_minor"] == 9500
    await service.fulfill(order)
    await service.fulfill(order)
    assert get_user(300)["referral_balance"] == 9.5
    assert get_user(300)["referral_balance_all"] == 9.5
    assert get_user(customer)["total_spent"] == 95


async def test_sync_failure_never_deletes_subscription(customer, remote):
    await service.fulfill(paid_order(customer))
    key = get_user_keys(customer)[0]
    remote.users.clear()
    with pytest.raises(ServiceError):
        await service.subscription_details(key)
    assert len(get_user_keys(customer)) == 1
