import sqlite3
from pathlib import Path

import pytest

from shop_bot.core.config import get_settings
from shop_bot.db.migrations import initialize_db
from shop_bot.db.repositories import get_user
from shop_bot.db.session import connect
from shop_bot.db.subscriptions import get_user_keys


def test_legacy_migration_preserves_data_and_never_invents_external_ids(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy.db"
    with sqlite3.connect(legacy) as conn:
        conn.executescript((Path(__file__).parent / "fixtures/legacy.sql").read_text())
        conn.execute(
            "INSERT INTO users(telegram_id,username,total_spent,trial_used) VALUES (123,'old',250,1)"
        )
        conn.execute(
            "INSERT INTO vpn_keys(user_id,host_name,xui_client_uuid,key_email,expiry_date) VALUES (123,'Old server','old-uuid','old@email','2030-01-01 00:00:00')"
        )
        conn.execute(
            "INSERT INTO plans(host_name,plan_name,months,price) VALUES ('Old server','Month',1,250)"
        )
        conn.execute(
            "INSERT INTO transactions(payment_id,user_id,status,amount_rub) VALUES ('historical',123,'paid',250)"
        )
    monkeypatch.setenv("DATABASE_PATH", str(legacy))
    get_settings.cache_clear()
    initialize_db()
    initialize_db()
    assert get_user(123)["total_spent"] == 250
    assert get_user(123)["trial_used"] == 1
    key = get_user_keys(123)[0]
    assert key["remnawave_user_id"] is None
    assert key["status"] == "needs_relink"
    assert key["key_id"] == 1
    with connect() as conn:
        assert conn.execute("SELECT payment_id FROM transactions").fetchone()[0] == "historical"
        assert conn.execute("SELECT enabled FROM plans").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM archive_vpn_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert Path(str(legacy) + ".pre-remnawave.bak").exists()


def test_local_identity_foreign_keys_and_idempotent_upgrade(customer):
    initialize_db()
    with connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == 1
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 6


@pytest.mark.parametrize("date", ["2025-03-09 02:30:00", "2025-11-02 01:30:00"])
def test_ambiguous_legacy_dates_roll_back_without_losing_source(tmp_path, monkeypatch, date):
    legacy = tmp_path / "dst.db"
    with sqlite3.connect(legacy) as conn:
        conn.executescript((Path(__file__).parent / "fixtures/legacy.sql").read_text())
        conn.execute("INSERT INTO users(telegram_id,username) VALUES (123,'old')")
        conn.execute(
            "INSERT INTO vpn_keys(user_id,host_name,xui_client_uuid,key_email,expiry_date) VALUES (123,'old','uuid','email',?)",
            (date,),
        )
    monkeypatch.setenv("DATABASE_PATH", str(legacy))
    monkeypatch.setenv("LEGACY_TIMEZONE", "America/New_York")
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="legacy timestamp"):
        initialize_db()
    with sqlite3.connect(legacy) as conn:
        assert conn.execute("SELECT expiry_date FROM vpn_keys").fetchone()[0] == date
        assert (
            conn.execute("SELECT 1 FROM sqlite_master WHERE name='archive_users'").fetchone()
            is None
        )


def test_v1_outbox_upgrade_and_transactional_rollback(tmp_path, monkeypatch):
    from shop_bot.db import readiness_migration
    from shop_bot.db.migrations import SCHEMA

    legacy = tmp_path / "v1.db"
    with sqlite3.connect(legacy) as conn:
        for statement in SCHEMA:
            conn.execute(statement)
        conn.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_migrations VALUES (1)")
        conn.execute(
            "INSERT INTO notifications(dedupe_key,telegram_id,payload) VALUES ('ambiguous',123,'{}')"
        )
    monkeypatch.setenv("DATABASE_PATH", str(legacy))
    get_settings.cache_clear()
    original = readiness_migration.upgrade

    def interrupted(conn):
        class Proxy:
            def execute(self, sql, *args):
                if "ADD COLUMN attempts" in sql:
                    raise sqlite3.OperationalError("interrupted migration")
                return conn.execute(sql, *args)

        return original(Proxy())

    monkeypatch.setattr("shop_bot.db.migrations.upgrade", interrupted)
    with pytest.raises(sqlite3.OperationalError):
        initialize_db()
    with sqlite3.connect(legacy) as conn:
        assert "status" not in {r[1] for r in conn.execute("PRAGMA table_info(notifications)")}
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 1
    monkeypatch.setattr("shop_bot.db.migrations.upgrade", original)
    initialize_db()
    initialize_db()
    with connect() as conn:
        assert conn.execute("SELECT status FROM notifications").fetchone()[0] == "uncertain"


def test_future_schema_rejects_downgrade():
    with connect() as conn:
        conn.execute("INSERT INTO schema_migrations VALUES (999)")
    with pytest.raises(ValueError, match="newer"):
        initialize_db()


def test_missing_legacy_expiry_uses_an_aware_expired_placeholder(tmp_path, monkeypatch):
    from shop_bot.core.time import parse_date, utcnow

    legacy = tmp_path / "no-expiry.db"
    with sqlite3.connect(legacy) as conn:
        conn.executescript((Path(__file__).parent / "fixtures/legacy.sql").read_text())
        conn.execute("INSERT INTO users(telegram_id,username) VALUES (123,'old')")
        conn.execute(
            "INSERT INTO vpn_keys(user_id,host_name,xui_client_uuid,key_email) VALUES (123,'old','uuid','email')"
        )
    monkeypatch.setenv("DATABASE_PATH", str(legacy))
    monkeypatch.setenv("LEGACY_TIMEZONE", "Asia/Tbilisi")
    get_settings.cache_clear()
    initialize_db()
    key = get_user_keys(123)[0]
    assert abs((utcnow() - parse_date(key["expiry_date"])).total_seconds()) < 5
    assert key["status"] == "needs_relink"
