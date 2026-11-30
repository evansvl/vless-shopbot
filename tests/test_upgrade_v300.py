"""Upgrade a copy of a v3.0.0 database (commit fca70ae, revision shop_0023) to the current head.

The copy is tests/fixtures/fca70ae/shop_0023.sql, the portable form of shop_0023.dump; see the
README there. Runs only against a disposable shopbot_test_* PostgreSQL database.
"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from helpers import migration_head
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from sunrise_infrastructure.migrations import upgrade

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "fca70ae"
MANIFEST = json.loads((FIXTURE / "manifest.json").read_text(encoding="utf-8"))


@pytest.fixture
def restored():
    """A fresh schema holding the fca70ae database exactly as it was dumped."""
    configured = os.environ.get("SHOPBOT_TEST_POSTGRES_URL")
    if not configured:
        pytest.skip("Set SHOPBOT_TEST_POSTGRES_URL to a disposable shopbot_test_* database.")
    url = make_url(configured)
    if url.get_backend_name() != "postgresql" or not (url.database or "").startswith(
        "shopbot_test_"
    ):
        pytest.fail(
            "Refusing to run destructive test cleanup outside a disposable shopbot_test_* database."
        )
    schema = "test_" + uuid4().hex
    root = create_engine(url, hide_parameters=True)
    with root.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(
        url.update_query_dict({"options": f"-csearch_path={schema}"}), hide_parameters=True
    )
    try:
        connection = engine.raw_connection()
        try:
            with connection.cursor() as cursor:
                # Without parameters the driver sends the whole script in one simple query.
                cursor.execute((FIXTURE / "shop_0023.sql").read_text(encoding="utf-8"))
            connection.commit()
        finally:
            connection.close()
        yield engine
    finally:
        engine.dispose()
        with root.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        root.dispose()


def digest_sql(table, columns):
    """Same query as tests/fixtures/fca70ae/build_dump.py; columns added later do not count."""
    names = ", ".join(f'"{name}"' for name in columns)
    return (
        "SELECT md5(coalesce(string_agg(r, chr(10) ORDER BY r COLLATE \"C\"), '')) "
        f'FROM (SELECT json_build_array({names})::text AS r FROM "{table}") AS rows'
    )


def state(engine):
    """Revision, row counts, row digests and key values, all rendered by PostgreSQL."""
    with engine.connect() as connection:
        connection.execute(text("SET TIME ZONE 'UTC'"))
        values = {}
        for table, spec in MANIFEST["values"].items():
            selected = ", ".join(f'"{column}"::text' for column in [spec["key"], *spec["columns"]])
            rows = connection.execute(text(f'SELECT {selected} FROM "{table}" ORDER BY 1'))
            values[table] = {row[0]: list(row[1:]) for row in rows}
        return dict(
            revision=connection.scalar(text("SELECT version_num FROM v5_alembic_version")),
            counts={
                table: connection.scalar(text(f'SELECT count(*) FROM "{table}"'))
                for table in MANIFEST["counts"]
            },
            digests={
                table: connection.scalar(text(digest_sql(table, columns)))
                for table, columns in MANIFEST["columns"].items()
            },
            values=values,
        )


# The revision table is the one row an upgrade is meant to change; it is checked on its own.
REVISION_TABLE = "v5_alembic_version"


def assert_preserved(current):
    assert current["counts"] == MANIFEST["counts"]
    for table, spec in MANIFEST["values"].items():
        if table != REVISION_TABLE:
            assert current["values"][table] == spec["rows"], table
    for table, digest in MANIFEST["digests"].items():
        if table != REVISION_TABLE:
            assert current["digests"][table] == digest, table


def test_fixture_is_the_fca70ae_schema(restored):
    current = state(restored)
    assert MANIFEST["source_commit"] == "fca70ae"
    assert current["revision"] == MANIFEST["revision"] == "shop_0023"
    assert_preserved(current)
    # Inputs of the planned balance migration: RUB money balances with nothing reserved.
    spec = MANIFEST["values"]["v5_accounts"]
    accounts = [dict(zip(spec["columns"], row, strict=True)) for row in spec["rows"].values()]
    credited = [row for row in accounts if float(row["credit_balance"]) > 0]
    assert len(credited) == 2
    assert all(row["credit_currency"] == "RUB" for row in credited)
    assert all(float(row["credit_reserved"]) == 0 for row in accounts)
    # fca70ae allows one subscription per account (uq_subscription_account).
    owners = [row[0] for row in MANIFEST["values"]["v5_subscriptions"]["rows"].values()]
    assert len(owners) == len(set(owners)) == 4


def test_upgrade_keeps_every_row_and_is_repeatable(restored):
    upgrade(restored)
    upgraded = state(restored)
    assert upgraded["revision"] == migration_head()
    assert_preserved(upgraded)
    upgrade(restored)
    assert state(restored) == upgraded
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: upgrade(restored), range(2)))
    assert state(restored) == upgraded


def test_two_parallel_upgrades_from_shop_0023_serialize(restored):
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: upgrade(restored), range(2)))
    upgraded = state(restored)
    assert upgraded["revision"] == migration_head()
    assert_preserved(upgraded)


def test_settings_and_subscription_are_readable_after_upgrade(restored, monkeypatch):
    from shop_bot.core.config import get_settings
    from shop_bot.port.commerce import Commerce
    from shop_bot.port.configuration import Configuration
    from shop_bot.port.context import install
    from shop_bot.port.settings import website_settings
    from sunrise_infrastructure.db import Database

    upgrade(restored)
    db = Database(restored.url)
    try:
        configuration = Configuration(db)
        values = configuration.all()
        for key, value in MANIFEST["site"].items():
            assert values[key] == value, key
        assert values["referral_percentage"] == "10" and values["referral_discount"] == "5"
        assert values["terms_url"] == "https://example.com/legal/terms"
        assert values["maintenance_enabled"] == "false"

        # The secrets were never stored; the runtime takes them from the environment.
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "7000000001:" + "x" * 35)
        monkeypatch.setenv("APPLICATION_URL", "https://vpn.example.com")
        monkeypatch.setenv("SESSION_SECRET", "s" * 64)
        get_settings.cache_clear()
        install(SimpleNamespace(configuration=configuration))
        try:
            instance = MANIFEST["values"]["v5_settings"]["rows"]["application_instance"][0]
            settings = website_settings(
                json.loads(instance)["id"],
                SimpleNamespace(
                    postgres_url=lambda: make_url("postgresql+psycopg://shopbot:x@db/shopbot"),
                    redis_url=lambda: "redis://localhost/0",
                ),
            )
        finally:
            install(None)
            get_settings.cache_clear()
        assert settings.app_name == "Example VPN"
        assert settings.instance.telegram_bot_username == "example_vpn_bot"
        assert settings.owner_id == MANIFEST["site"]["admin_telegram_id"]
        assert settings.panel_base_url == "https://panel.example.com"

        expected = MANIFEST["dashboard"]
        spec = MANIFEST["values"]["v5_subscriptions"]
        binding = dict(zip(spec["columns"], spec["rows"][expected["subscription_id"]], strict=True))
        dashboard = Commerce(db, local_test=True).dashboard(int(expected["account_id"]))
        (subscription,) = dashboard["subscriptions"]
        assert subscription["id"] == expected["subscription_id"]
        assert subscription["connection_url"] == binding["connection_url"]
        assert binding["panel_user_id"] and binding["short_uuid"]
        assert subscription["connection_url"].startswith("https://sub.example.com/")
        assert len(subscription["segments"]) == 1
    finally:
        db.engine.dispose()
