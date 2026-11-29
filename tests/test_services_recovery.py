"""Production readiness regressions: services."""

import asyncio
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from helpers import FakeBot
from test_subscriptions import paid_order

from shop_bot.bot.notifications import deliver_pending
from shop_bot.core.exceptions import ProvisioningError, ServiceError
from shop_bot.core.time import parse_date, utcnow
from shop_bot.db import commerce, notifications
from shop_bot.db import trials as trial_repo
from shop_bot.db.backup import atomic_backup
from shop_bot.db.session import connect
from shop_bot.db.settings import update_setting
from shop_bot.db.subscriptions import get_user_keys
from shop_bot.services import subscriptions
from shop_bot.services.subscriptions import operations, runtime


async def test_unresolved_renewal_cannot_be_overtaken(customer, remote, monkeypatch):
    await subscriptions.fulfill(paid_order(customer))
    key = get_user_keys(customer)[0]
    first = paid_order(customer, "extend", key["key_id"])
    original = operations.finish

    def interrupted(*args):
        raise sqlite3.OperationalError("simulated commit failure")

    monkeypatch.setattr(operations, "finish", interrupted)
    with pytest.raises(ProvisioningError):
        await subscriptions.fulfill(first)
    target = remote.users[1]["expireAt"]
    second = paid_order(customer, "extend", key["key_id"])
    monkeypatch.setattr(operations, "finish", original)
    with pytest.raises(ProvisioningError):
        await subscriptions.fulfill(second)
    assert remote.users[1]["expireAt"] == target
    await subscriptions.fulfill(first)
    await subscriptions.fulfill(second)
    assert parse_date(remote.users[1]["expireAt"]) == parse_date(target) + timedelta(days=30)
    await subscriptions.fulfill(first)
    assert parse_date(remote.users[1]["expireAt"]) == parse_date(target) + timedelta(days=30)


async def test_external_extension_is_never_shortened(customer, remote):
    await subscriptions.fulfill(paid_order(customer))
    key = get_user_keys(customer)[0]
    renewal = paid_order(customer, "extend", key["key_id"])
    remote.lose_response = True
    with pytest.raises(ProvisioningError):
        await subscriptions.fulfill(renewal)
    extra = utcnow() + timedelta(days=365)
    remote.users[1]["expireAt"] = extra.isoformat()
    await subscriptions.fulfill(renewal)
    assert parse_date(remote.users[1]["expireAt"]) == extra


def test_concurrent_trial_claim_has_one_order(customer):
    from shop_bot.db.catalog import get_plan_by_id

    plan = get_plan_by_id(1)
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(
            pool.map(lambda n: trial_repo.create_trial_order(customer, plan, 3, str(n)), range(24))
        )
    assert len(set(ids)) == 1
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM payments").fetchone()[0] == 1


async def test_corrupt_config_after_remote_write_cannot_prevent_finalization(
    customer, remote, monkeypatch
):
    original = remote.handle

    def handle(request):
        result = original(request)
        if request.method == "POST":
            update_setting("referral_percentage", "broken")
            update_setting("admin_telegram_id", "broken")
        return result

    import httpx

    from shop_bot.integrations.remnawave.client import RemnawaveClient

    monkeypatch.setattr(
        runtime,
        "remote_client",
        lambda: RemnawaveClient(
            "https://panel.example", "token", transport=httpx.MockTransport(handle)
        ),
    )
    order = paid_order(customer)
    await subscriptions.fulfill(order)
    assert commerce.get_order(order)["status"] == "fulfilled"


async def test_corrupt_config_before_remote_write_fails_without_side_effect(customer, remote):
    update_setting("referral_percentage", "NaN")
    with pytest.raises(ProvisioningError):
        await subscriptions.fulfill(paid_order(customer))
    assert remote.users == {}


async def test_durable_revoke_retries_after_lost_response(customer, remote):
    await subscriptions.fulfill(paid_order(customer))
    remote.fail_writes = True
    with pytest.raises(Exception):
        await subscriptions.revoke_user(customer)
    assert get_user_keys(customer)[0]["desired_status"] == "DISABLED"
    remote.fail_writes = False
    # Remote fixture action endpoints are handled explicitly here.
    original = remote.handle

    def handle(request):
        if request.url.path.endswith("/actions/disable"):
            import httpx

            remote.users[1]["status"] = "DISABLED"
            return httpx.Response(200, json={"response": remote.users[1]})
        return original(request)

    remote.handle = handle
    await subscriptions.subscription_details(get_user_keys(customer)[0])
    assert get_user_keys(customer)[0]["status"] == "DISABLED"


def test_sqlite_backup_includes_wal_and_does_not_publish_partial(tmp_path, monkeypatch):
    from shop_bot.db import backup

    source, target = tmp_path / "source.db", tmp_path / "copy.db"
    connection = sqlite3.connect(source)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE records(value)")
        connection.execute("INSERT INTO records VALUES ('committed')")
        connection.commit()
        original = os.replace

        def fail(*args):
            raise OSError("interrupted before publication")

        monkeypatch.setattr(backup.os, "replace", fail)
        with pytest.raises(OSError):
            atomic_backup(source, target)
        assert not target.exists()
        monkeypatch.setattr(backup.os, "replace", original)
        atomic_backup(source, target)
        with sqlite3.connect(target) as copied:
            assert copied.execute("SELECT value FROM records").fetchone()[0] == "committed"
    finally:
        connection.close()


@pytest.mark.parametrize("value", ["NaN", "-1", "0", "broken"])
def test_corrupt_withdrawal_minimum_fails_closed(customer, value):
    from shop_bot.services.referrals import request_withdrawal

    update_setting("minimum_withdrawal", value)
    with pytest.raises(ServiceError):
        request_withdrawal(customer, "details")


@pytest.mark.parametrize("price,traffic", [("0.001", "0"), ("1e100", "0"), ("100", str(2**63))])
def test_plan_rejects_unstorable_or_zero_rounded_values(price, traffic):
    from shop_bot.db.catalog import save_plan

    with pytest.raises(ServiceError):
        save_plan(
            dict(
                plan_name="x",
                months="1",
                price=price,
                traffic_limit_bytes=traffic,
                internal_squads="11111111-1111-4111-8111-111111111111",
            )
        )


def test_malformed_credentials_fail_at_startup():
    from shop_bot.services.settings import initialize_credentials

    update_setting("panel_password_hash", "corrupt")
    with pytest.raises(ValueError, match="Invalid panel_password_hash"):
        initialize_credentials()


async def test_old_bot_rows_do_not_starve_new_bot(customer, remote):
    await subscriptions.fulfill(paid_order(customer))
    with connect() as conn:
        for i in range(101):
            conn.execute(
                "INSERT INTO notifications(dedupe_key,telegram_id,payload,bot_id) VALUES (?,?,?,?)",
                (f"old:{i}", customer, "{}", 999),
            )
    bot = FakeBot()
    await deliver_pending(bot)
    assert bot.calls == 1
    assert not notifications.pending(bot.id)


async def test_remote_username_collision_fails_without_modifying_other_user(customer, remote):
    from conftest import user_response

    order = paid_order(customer)
    username = "shop_" + order.replace("-", "")[:30]
    remote.users[1] = user_response(username=username, telegramId=999)
    with pytest.raises(ProvisioningError):
        await subscriptions.fulfill(order)
    assert not any(method == "PATCH" for method, _, _ in remote.calls)


@pytest.mark.parametrize("value", ["-1", "0", "broken", "999999999999"])
async def test_invalid_trial_duration_does_not_consume_claim(customer, value):
    update_setting("trial_duration_days", value)
    with pytest.raises(ServiceError):
        await subscriptions.create_trial(customer)
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM trials").fetchone()[0] == 0


async def test_duplicate_admin_configuration_only_queues_one_notice(customer, remote):
    update_setting("admin_telegram_id", "00100,100,+100")
    await subscriptions.fulfill(paid_order(customer))
    with connect() as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM notifications WHERE dedupe_key LIKE 'admin:%'"
            ).fetchone()[0]
            == 1
        )


def test_credentials_migration_is_atomic(monkeypatch):
    from contextlib import contextmanager

    from shop_bot.services import settings

    update_setting("panel_password", "legacy-strong-password")
    original = settings.connect

    @contextmanager
    def interrupted(**kwargs):
        with original(**kwargs) as conn:

            class Proxy:
                def execute(self, sql, args=()):
                    if args and args[0] == "panel_login":
                        raise sqlite3.OperationalError("interrupted credential migration")
                    return conn.execute(sql, args)

            yield Proxy()

    monkeypatch.setattr(settings, "connect", interrupted)
    with pytest.raises(sqlite3.OperationalError):
        settings.initialize_credentials()
    with connect() as conn:
        assert (
            conn.execute("SELECT 1 FROM bot_settings WHERE key='panel_password_hash'").fetchone()
            is None
        )
        assert (
            conn.execute("SELECT value FROM bot_settings WHERE key='panel_password'").fetchone()[0]
            == "legacy-strong-password"
        )


async def test_failed_recovery_batch_does_not_starve_later_paid_order(customer, remote):
    for i in range(51):
        order = paid_order(customer)
        with connect() as conn:
            conn.execute("UPDATE payments SET metadata='broken' WHERE id=?", (order,))
    good = paid_order(customer)
    await subscriptions.recover_payments()
    await subscriptions.recover_payments()
    assert commerce.get_order(good)["status"] == "fulfilled"


async def test_later_revoke_wins_over_interrupted_renewal(customer, remote):
    await subscriptions.fulfill(paid_order(customer))
    renewal = paid_order(customer, "extend", 1)
    remote.lose_response = True
    with pytest.raises(ProvisioningError):
        await subscriptions.fulfill(renewal)
    await subscriptions.revoke_user(customer)
    await subscriptions.fulfill(renewal)
    assert get_user_keys(customer)[0]["status"] == "DISABLED"
    assert get_user_keys(customer)[0]["desired_status"] == "DISABLED"
    assert remote.users[1]["status"] == "DISABLED"


async def test_stale_sync_does_not_undo_new_renewal_after_revoke(customer, remote):
    await subscriptions.fulfill(paid_order(customer))
    await subscriptions.revoke_user(customer)
    stale = get_user_keys(customer)[0]
    await subscriptions.fulfill(paid_order(customer, "extend", 1))
    assert get_user_keys(customer)[0]["desired_status"] is None
    await subscriptions.subscription_details(stale)
    assert remote.users[1]["status"] == "ACTIVE"


async def test_multi_subscription_revoke_records_all_intents_before_remote_call(customer, remote):
    await subscriptions.fulfill(paid_order(customer))
    await subscriptions.fulfill(paid_order(customer))
    remote.fail_writes = True
    with pytest.raises(Exception):
        await subscriptions.revoke_user(customer)
    assert all(k["desired_status"] == "DISABLED" for k in get_user_keys(customer))
    remote.fail_writes = False
    for key in get_user_keys(customer):
        await subscriptions.subscription_details(key)
    assert all(k["status"] == "DISABLED" for k in get_user_keys(customer))


async def test_concurrent_relink_has_one_winner_and_valid_owner(customer, remote):
    from conftest import user_response

    from shop_bot.db.repositories import get_user

    remote.users[1] = user_response(id=1, username="one", telegramId=customer)
    remote.users[2] = user_response(id=2, username="two", telegramId=customer)
    with connect() as conn:
        conn.execute(
            "INSERT INTO subscriptions(id,local_user_id,expiry_date) VALUES (1,?,?)",
            (get_user(customer)["id"], utcnow().isoformat()),
        )
    results = await asyncio.gather(
        subscriptions.relink_subscription(1, 1),
        subscriptions.relink_subscription(1, 2),
        return_exceptions=True,
    )
    assert len([r for r in results if isinstance(r, ServiceError)]) == 1
    assert get_user_keys(customer)[0]["remnawave_user_id"] in (1, 2)


def test_relink_repository_cannot_report_success_for_missing_key():
    from conftest import user_response

    from shop_bot.db.subscriptions import relink
    from shop_bot.integrations.remnawave.models import RemoteUser

    with pytest.raises(ServiceError):
        relink(999, RemoteUser.model_validate(user_response()))
