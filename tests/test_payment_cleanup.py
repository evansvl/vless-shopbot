"""Supported-provider contracts and safe upgrade from the previous pre-release schema."""

import pytest
from helpers import signed_payment
from test_bot import setup_bot, update

from shop_bot.bot.keyboards import create_payment_method_keyboard
from shop_bot.core.exceptions import ServiceError
from shop_bot.db import commerce
from shop_bot.db.migrations import initialize_db
from shop_bot.db.session import connect
from shop_bot.db.settings import get_all_settings, update_setting
from shop_bot.integrations.payments import CHECKOUT_PROVIDERS, PROVIDERS
from shop_bot.integrations.payments.common import Invoice, PaymentError
from shop_bot.services import orders, payments, subscriptions
from shop_bot.services.settings import public_settings, save_settings

REMOVED = ("yookassa", "tonconnect")
OLD_SETTINGS = (
    "yookassa_shop_id",
    "yookassa_secret_key",
    "receipt_email",
    "sbp_enabled",
    "ton_wallet_address",
    "tonapi_key",
)


def test_registry_and_keyboard_ignore_unsupported_entries():
    assert set(PROVIDERS) == {"platega", "cryptobot", "heleket", "telegram_stars"}
    assert set(CHECKOUT_PROVIDERS) == {"platega", "cryptobot", "telegram_stars"}
    keyboard = create_payment_method_keyboard(
        dict(
            platega=True,
            cryptobot=True,
            heleket=True,
            telegram_stars=True,
            yookassa=True,
            tonconnect=True,
        ),
        "new",
        0,
    )
    callbacks = [b.callback_data for row in keyboard.inline_keyboard for b in row]
    # Heleket keeps only old callback routes: it never gets a payment button.
    assert callbacks == [
        "pay_platega",
        "pay_cryptobot",
        "pay_telegram_stars",
        "back_to_email_prompt",
    ]
    assert all(len(row) == 1 for row in keyboard.inline_keyboard)
    empty = create_payment_method_keyboard({}, "extend", 1)
    assert [[b.callback_data for b in row] for row in empty.inline_keyboard] == [
        ["back_to_email_prompt"]
    ]


@pytest.mark.parametrize("provider", REMOVED)
async def test_unsupported_provider_cannot_create_or_confirm_payment(customer, provider):
    with pytest.raises(ServiceError):
        orders.create_order(customer, 1, "new", 0, provider)
    with pytest.raises(ServiceError):
        await payments.checkout(customer, dict(plan_id=1, action="new", key_id=0), provider)
    with pytest.raises(PaymentError):
        await payments.accept_webhook(provider, {})
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM payments").fetchone()[0] == 0


def test_removed_settings_not_saved_or_exposed():
    from werkzeug.datastructures import MultiDict

    save_settings(MultiDict({key: "unwanted-secret" for key in OLD_SETTINGS}))
    assert not any(key in get_all_settings() for key in OLD_SETTINGS)
    update_setting("unknown_historical_secret", "private-value")
    assert "unknown_historical_secret" not in public_settings()
    assert set(payments.payment_methods()) == set(CHECKOUT_PROVIDERS)
    assert not any(payments.payment_methods().values())


@pytest.mark.parametrize("retired", REMOVED)
async def test_previous_schema_upgrade_preserves_generic_records_and_retires_unused_state(
    customer, remote, retired
):
    active = orders.create_order(customer, 1, "new", 0, "cryptobot")
    commerce.confirm_payment(active["id"], "cryptobot", "active", 10000, "RUB")
    with connect() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version=3")
        conn.execute(
            "CREATE TABLE chain_receipts(tx_hash TEXT PRIMARY KEY,payment_id TEXT NOT NULL REFERENCES payments(id))"
        )
        conn.execute("INSERT INTO chain_receipts VALUES (?,?)", ("old-receipt", active["id"]))
        conn.executemany(
            "INSERT INTO bot_settings(key,value) VALUES (?,?)",
            [(key, "old-secret") for key in OLD_SETTINGS],
        )
        conn.execute(
            "INSERT INTO payments(id,local_user_id,provider,amount_minor,metadata,status) VALUES ('historical',?,?,10000,?,'paid')",
            (active["local_user_id"], retired, active["metadata"]),
        )
    snapshot = commerce.get_order(active["id"])
    initialize_db()
    initialize_db()
    assert commerce.get_order(active["id"]) == snapshot
    assert commerce.get_order("historical")["status"] == "paid"
    assert not any(key in get_all_settings() for key in OLD_SETTINGS)
    with connect() as conn:
        assert (
            conn.execute("SELECT tx_hash FROM archive_chain_receipts").fetchone()[0]
            == "old-receipt"
        )
        assert (
            conn.execute("SELECT 1 FROM sqlite_master WHERE name='chain_receipts'").fetchone()
            is None
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    await subscriptions.recover_payments()
    assert commerce.get_order(active["id"])["status"] == "fulfilled"
    assert commerce.get_order("historical")["status"] == "paid"
    with pytest.raises(ServiceError):
        await subscriptions.fulfill("historical")


def test_cleanup_migration_rolls_back_atomically(monkeypatch):
    from shop_bot.db.payment_cleanup_migration import upgrade

    with connect() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version=3")
        conn.executemany(
            "INSERT INTO bot_settings(key,value) VALUES (?,?)",
            [(key, "old-secret") for key in OLD_SETTINGS],
        )

    def interrupted(conn):
        class Proxy:
            def execute(self, sql, *args):
                if "INSERT INTO schema_migrations" in sql:
                    raise RuntimeError("simulated process failure")
                return conn.execute(sql, *args)

            def executemany(self, *args):
                return conn.executemany(*args)

        return upgrade(Proxy())

    monkeypatch.setattr("shop_bot.db.migrations.cleanup_payments", interrupted)
    with pytest.raises(RuntimeError):
        initialize_db()
    assert all(key in get_all_settings() for key in OLD_SETTINGS)
    monkeypatch.setattr("shop_bot.db.migrations.cleanup_payments", upgrade)
    initialize_db()
    assert not any(key in get_all_settings() for key in OLD_SETTINGS)


async def test_purchase_renewal_callbacks_and_persistent_replay(
    customer, remote, checkout_provider, monkeypatch
):
    created = []

    async def create(order):
        created.append(order["id"])
        return Invoice(order["id"], "https://pay.example/" + order["id"])

    monkeypatch.setattr(PROVIDERS[checkout_provider], "create_invoice", create)
    bot, dp, session = await setup_bot()
    try:
        for callback in (
            "buy_new_key",
            "buy_1_new_0",
            "back_to_plans",
            "buy_1_new_0",
            "skip_email",
            "back_to_email_prompt",
            "skip_email",
            "pay_" + checkout_provider,
        ):
            await dp.feed_update(bot, update(callback=callback))
        assert len(created) == 1
        first = created[0]
        await payments.accept_webhook(
            checkout_provider, *signed_payment(checkout_provider, first, provider_id=first)
        )
        await subscriptions.recover_payments()
        for callback in (
            "extend_key_1",
            "buy_1_extend_1",
            "skip_email",
            "pay_" + checkout_provider,
        ):
            await dp.feed_update(bot, update(callback=callback))
        assert len(created) == 2
        renewal = created[1]
        before = remote.users[1]["expireAt"]
        await payments.accept_webhook(
            checkout_provider, *signed_payment(checkout_provider, renewal, provider_id=renewal)
        )
        await subscriptions.recover_payments()
        assert remote.users[1]["expireAt"] > before
    finally:
        await bot.session.close()
        await dp.storage.close()
    bot, dp, session = await setup_bot()
    try:
        await dp.feed_update(bot, update(callback="pay_" + checkout_provider))
        assert len(created) == 2
        assert commerce.get_order(renewal)["status"] == "fulfilled"
    finally:
        await bot.session.close()
        await dp.storage.close()


@pytest.mark.parametrize("callback", ["pay_yookassa", "pay_tonconnect"])
async def test_retired_callbacks_use_stale_button_fallback(customer, callback):
    bot, dp, session = await setup_bot()
    try:
        for data in ("buy_new_key", "buy_1_new_0", "skip_email", callback):
            await dp.feed_update(bot, update(callback=data))
        with connect() as conn:
            assert conn.execute("SELECT count(*) FROM payments").fetchone()[0] == 0
        assert any("Кнопка устарела" in (getattr(call, "text", "") or "") for call in session.calls)
    finally:
        await bot.session.close()
        await dp.storage.close()


def test_fresh_schema_has_no_unused_receipt_tables_or_provider_settings():
    with connect() as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert not {"chain_receipts", "archive_chain_receipts"} & tables
    assert not set(OLD_SETTINGS) & get_all_settings().keys()
