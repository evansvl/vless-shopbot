"""Safe additive upgrades from the actual previous unreleased schema."""

import sqlite3

import pytest

from shop_bot.core.config import get_settings
from shop_bot.db import payment_lifecycle_migration
from shop_bot.db.migrations import SCHEMA, initialize_db
from shop_bot.db.payment_cleanup_migration import upgrade as cleanup
from shop_bot.db.readiness_migration import upgrade as readiness
from shop_bot.db.repositories import get_user
from shop_bot.db.session import connect


def previous_database(path):
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        for statement in SCHEMA:
            conn.execute(statement)
        conn.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_migrations VALUES (1)")
        readiness(conn)
        cleanup(conn)
        conn.execute(
            "INSERT INTO users(id,telegram_id,total_spent,referral_balance) VALUES (1,100,199.99,0.30)"
        )
        conn.execute("INSERT INTO plans(plan_id,plan_name,months,price) VALUES (1,'old',1,199.99)")
        for provider in ("cryptobot", "heleket"):
            for status in ("pending", "fulfilled"):
                conn.execute(
                    "INSERT INTO payments(id,local_user_id,provider,provider_id,amount_minor,status,metadata) VALUES (?,1,?,?,19999,?,'{}')",
                    (provider + status, provider, status, status),
                )
        conn.execute(
            "INSERT INTO transactions(payment_id,user_id,status,amount_rub) VALUES ('historical',100,'fulfilled',199.99)"
        )
        conn.execute(
            "INSERT INTO notifications(dedupe_key,telegram_id,payload,status) VALUES ('notice',100,'{}','pending')"
        )


def test_previous_schema_preserves_pending_fulfilled_history_and_outbox(tmp_path, monkeypatch):
    path = tmp_path / "previous.db"
    previous_database(path)
    with sqlite3.connect(path) as conn:
        before = conn.execute(
            "SELECT id,provider,provider_id,amount_minor,status,metadata FROM payments ORDER BY id"
        ).fetchall()
    monkeypatch.setenv("DATABASE_PATH", str(path))
    get_settings.cache_clear()
    initialize_db()
    initialize_db()
    with connect() as conn:
        after = conn.execute(
            "SELECT id,provider,provider_id,amount_minor,status,metadata FROM payments ORDER BY id"
        ).fetchall()
        assert [tuple(row) for row in after] == before
        assert conn.execute("SELECT status FROM notifications").fetchone()[0] == "pending"
        assert conn.execute("SELECT amount_rub_minor FROM transactions").fetchone()[0] == 19999
        assert conn.execute("SELECT price_minor FROM plans").fetchone()[0] == 19999
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    user = get_user(100)
    assert user["total_spent_minor"] == 19999 and user["referral_balance_minor"] == 30


def test_payment_upgrade_rolls_back_schema_and_money_backfill(tmp_path, monkeypatch):
    path = tmp_path / "interrupted.db"
    previous_database(path)
    monkeypatch.setenv("DATABASE_PATH", str(path))
    get_settings.cache_clear()
    original = payment_lifecycle_migration.upgrade

    def interrupted(conn):
        class Proxy:
            def execute(self, sql, *args):
                if "INSERT INTO schema_migrations" in sql:
                    raise sqlite3.OperationalError("simulated power loss")
                return conn.execute(sql, *args)

        return original(Proxy())

    monkeypatch.setattr("shop_bot.db.migrations.payment_lifecycle", interrupted)
    with pytest.raises(sqlite3.OperationalError):
        initialize_db()
    with connect() as conn:
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 3
        assert "provider_context" not in {
            row[1] for row in conn.execute("PRAGMA table_info(payments)")
        }
        assert "total_spent_minor" not in {
            row[1] for row in conn.execute("PRAGMA table_info(users)")
        }
        assert conn.execute("SELECT count(*) FROM payments").fetchone()[0] == 4
    monkeypatch.setattr("shop_bot.db.migrations.payment_lifecycle", original)
    initialize_db()
    assert get_user(100)["total_spent_minor"] == 19999
