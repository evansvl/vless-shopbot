import sqlite3

import pytest

from shop_bot.core.config import get_settings
from shop_bot.db.migrations import initialize_db
from shop_bot.db.session import connect


def test_local_identity_foreign_keys_and_idempotent_upgrade(customer):
    initialize_db()
    with connect() as conn:
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == 1
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 6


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
