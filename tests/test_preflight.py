"""shop_bot.port.preflight: the read-only database check the installer runs before it stops the app.

A 2.x (3x-ui) database is refused with the owner's text (7.12.2026) in either runtime. Commerce rows
in a 3.0.0 SQLite database come only from the SQLite runtime (CUSTOMER_RUNTIME=false); the
customer runtime keeps them in PostgreSQL, so switching to it would hide them. That stays refused.
"""

import hashlib
from types import SimpleNamespace

import pytest
from test_installer_2x import REFUSAL, legacy_db, v3_db

from shop_bot.port import preflight


def digest(path):
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(path.parent.iterdir())
    }


@pytest.mark.parametrize("rows", [True, False], ids=["with_rows", "schema_only"])
def test_a_2x_database_is_refused_with_the_owner_text_and_not_changed(tmp_path, rows):
    db = tmp_path / "users.db"
    legacy_db(db, rows=rows)
    before = digest(db)
    with pytest.raises(ValueError) as refused:
        preflight.check(db)
    assert str(refused.value) == REFUSAL
    assert digest(db) == before


@pytest.mark.parametrize("table", ["xui_hosts", "vpn_keys"])
def test_one_2x_table_is_enough(tmp_path, table):
    import sqlite3

    db = tmp_path / "users.db"
    with sqlite3.connect(db) as conn:
        conn.execute(f"CREATE TABLE {table} (x)")
    conn.close()
    with pytest.raises(ValueError, match="^v3.0.0 — новая версия на Remnawave"):
        preflight.refuse_2x(db)


def test_a_3_0_0_database_passes(tmp_path):
    db = tmp_path / "users.db"
    v3_db(db)
    preflight.check(db)


def test_a_3_0_0_database_that_archived_2x_tables_passes(tmp_path):
    db = tmp_path / "users.db"
    v3_db(db, archived_2x=True)
    preflight.check(db)


def test_missing_and_empty_files_pass(tmp_path):
    preflight.check(tmp_path / "missing.db")
    (tmp_path / "empty.db").touch()
    preflight.check(tmp_path / "empty.db")
    assert not (tmp_path / "missing.db").exists()


def sqlite_runtime_sales(db):
    import sqlite3

    v3_db(db)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO plans(plan_name,months,price) VALUES ('M',1,100)")
    conn.close()


def test_sqlite_runtime_sales_stay_refused_for_the_customer_runtime(tmp_path):
    db = tmp_path / "users.db"
    sqlite_runtime_sales(db)
    with pytest.raises(ValueError, match="reviewed import"):
        preflight.check(db)
    preflight.refuse_2x(db)


def settings(db, customer_runtime):
    return lambda: SimpleNamespace(database_path=db, customer_runtime=customer_runtime)


@pytest.mark.parametrize("customer_runtime", [True, False])
def test_main_refuses_2x_in_either_runtime(tmp_path, monkeypatch, customer_runtime):
    db = tmp_path / "users.db"
    legacy_db(db)
    monkeypatch.setattr(preflight, "get_settings", settings(db, customer_runtime))
    with pytest.raises(ValueError, match="^v3.0.0 — новая версия на Remnawave"):
        preflight.main()


def test_main_checks_sqlite_sales_only_for_the_customer_runtime(tmp_path, monkeypatch):
    db = tmp_path / "users.db"
    sqlite_runtime_sales(db)
    monkeypatch.setattr(preflight, "get_settings", settings(db, False))
    preflight.main()
    monkeypatch.setattr(preflight, "get_settings", settings(db, True))
    with pytest.raises(ValueError, match="reviewed import"):
        preflight.main()
