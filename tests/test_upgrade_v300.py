"""Upgrade a copy of a v3.0.0 database (commit fca70ae, revision shop_0023) to the current head.

The copy is tests/fixtures/fca70ae/shop_0023.sql, the portable form of shop_0023.dump; see the
README there. Runs only against a disposable shopbot_test_* PostgreSQL database.
"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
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


def digest_sql(table, columns, *, where="TRUE", replace=None):
    """Same query as tests/fixtures/fca70ae/build_dump.py; columns added later do not count.

    `where` leaves out rows an upgrade added; `replace` maps a column to the SQL expression of
    its value before the upgrade.
    """
    replace = replace or {}
    names = ", ".join(replace.get(name, f'"{name}"') for name in columns)
    return (
        "SELECT md5(coalesce(string_agg(r, chr(10) ORDER BY r COLLATE \"C\"), '')) "
        f'FROM (SELECT json_build_array({names})::text AS r FROM "{table}" WHERE {where}) AS rows'
    )


# What shop_0025 adds to the fca70ae rows: the cash credit moves into the main balance with one
# `balance_transfer` row per customer in the credit journal, and `balance.enabled` is switched on.
TRANSFER = "provenance = 'balance_transfer'"
BALANCE_SETTING = "site:shop.balance.enabled"
# shop_0027 adds the bot ID of the installation (row 2.5).
BOT_CODE_SETTING = "site:install.telegram.bot_code"
ADDED = {
    "v5_credit_ledger": f"NOT ({TRANSFER})",
    "v5_settings": f"key NOT IN ('{BALANCE_SETTING}', '{BOT_CODE_SETTING}')",
}
# A moved credit is credit_balance before the upgrade minus its transfer row (a negative amount).
CREDIT_BEFORE = {
    "v5_accounts": {
        "credit_balance": (
            "credit_balance - coalesce((SELECT sum(l.amount) FROM v5_credit_ledger l"
            f" WHERE l.account_id = v5_accounts.id AND l.{TRANSFER}), 0)"
        )
    }
}


def credits():
    """Customers of the fixture with a cash credit: id -> credit_balance in kopecks."""
    spec = MANIFEST["values"]["v5_accounts"]
    found = {}
    for key, row in spec["rows"].items():
        values = dict(zip(spec["columns"], row, strict=True))
        if Decimal(values["credit_balance"]) > 0:
            found[int(key)] = int(Decimal(values["credit_balance"]) * 100)
    return found


def state(engine):
    """Revision, row counts, row digests and key values, all rendered by PostgreSQL.

    Rows a revision added (`ADDED`) and values it moved (`CREDIT_BEFORE`) are read as they were
    before it, so the result compares with the manifest; `moved` shows what shop_0025 wrote.
    """
    with engine.connect() as connection:
        connection.execute(text("SET TIME ZONE 'UTC'"))
        upgraded = connection.scalar(text("SELECT to_regclass('v5_balance_ledger')")) is not None
        added = ADDED if upgraded else {}
        before = CREDIT_BEFORE if upgraded else {}
        values = {}
        for table, spec in MANIFEST["values"].items():
            replace = before.get(table, {})
            selected = ", ".join(
                f"({replace.get(column, chr(34) + column + chr(34))})::text"
                for column in [spec["key"], *spec["columns"]]
            )
            where = added.get(table, "TRUE")
            rows = connection.execute(
                text(f'SELECT {selected} FROM "{table}" WHERE {where} ORDER BY 1')
            )
            values[table] = {row[0]: list(row[1:]) for row in rows}
        return dict(
            revision=connection.scalar(text("SELECT version_num FROM v5_alembic_version")),
            counts={
                table: connection.scalar(
                    text(f'SELECT count(*) FROM "{table}" WHERE {added.get(table, "TRUE")}')
                )
                for table in MANIFEST["counts"]
            },
            digests={
                table: connection.scalar(
                    text(
                        digest_sql(
                            table,
                            columns,
                            where=added.get(table, "TRUE"),
                            replace=before.get(table),
                        )
                    )
                )
                for table, columns in MANIFEST["columns"].items()
            },
            values=values,
            moved=moved(connection) if upgraded else None,
        )


def moved(connection):
    """What shop_0025 wrote: balances, their journal, credit rows and the balance switch."""
    rows = connection.execute(
        text(
            "SELECT id, balance_kop, referral_balance_kop, credit_balance::text,"
            " credit_reserved::text, credit_currency, bonus_balance::text, bonus_reserved::text"
            " FROM v5_accounts ORDER BY id"
        )
    )
    ledger = connection.execute(
        text(
            "SELECT account_id, kind, amount_kop, payment_id, ref, comment, created_by"
            " FROM v5_balance_ledger ORDER BY id"
        )
    )
    transfers = connection.execute(
        text(
            "SELECT account_id, original_account_id, operation, amount::text, currency"
            f" FROM v5_credit_ledger WHERE {TRANSFER} ORDER BY account_id"
        )
    )
    setting = connection.scalar(
        text("SELECT value::text FROM v5_settings WHERE key = :key"), {"key": BALANCE_SETTING}
    )
    return dict(
        accounts={row[0]: list(row[1:]) for row in rows},
        ledger=[list(row) for row in ledger],
        transfers=[list(row) for row in transfers],
        setting=setting,
        bonus_ledger=connection.scalar(text(digest_sql("v5_bonus_ledger", BONUS_COLUMNS))),
        new_rows={
            table: connection.scalar(text(f"SELECT count(*) FROM {table}"))
            for table in (
                "v5_payment_refund_events",
                "v5_referral_ledger",
                "v5_payout_details",
                "v5_withdrawal_requests",
            )
        },
    )


BONUS_COLUMNS = ("id", "account_id", "operation", "amount", "created_at", "kind", "payment_id")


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
    # Inputs of the balance migration shop_0025: RUB money balances with nothing reserved.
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


def test_shop_0028_numbers_the_subscriptions_and_starts_the_counters(restored):
    """Every fca70ae subscription becomes #1; a customer with one counts on from 2 (plan 6.1)."""
    upgrade(restored)
    with restored.connect() as connection:
        seqs = connection.execute(text("SELECT seq FROM v5_subscriptions")).scalars().all()
        counters = dict(
            connection.execute(
                text(
                    "SELECT a.id, a.next_subscription_seq FROM v5_accounts a"
                    " WHERE EXISTS (SELECT 1 FROM v5_subscriptions s WHERE s.account_id = a.id)"
                )
            ).all()
        )
        others = set(
            connection.execute(
                text(
                    "SELECT a.next_subscription_seq FROM v5_accounts a WHERE NOT EXISTS"
                    " (SELECT 1 FROM v5_subscriptions s WHERE s.account_id = a.id)"
                )
            ).scalars()
        )
        unique = connection.execute(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                " WHERE conname = 'uq_v5_subscriptions_account_seq'"
                " AND connamespace = current_schema()::regnamespace"
            )
        ).scalar()
        old = connection.execute(
            # Only this test's schema: tests running in parallel hold other copies.
            text(
                "SELECT count(*) FROM pg_constraint WHERE conname = 'uq_subscription_account'"
                " AND connamespace = current_schema()::regnamespace"
            )
        ).scalar()
    assert len(seqs) == 4 and set(seqs) == {1}
    assert len(counters) == 4 and set(counters.values()) == {2}
    assert others <= {1}
    assert unique == "UNIQUE (account_id, seq)" and old == 0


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


def test_upgrade_moves_the_cash_credit_into_the_main_balance(restored):
    """shop_0025 (plan 6.1): 120.50 and 250.00 RUB become system adjustments, once."""
    expected = credits()
    assert sorted(expected.values()) == [12_050, 25_000]
    with restored.connect() as connection:
        bonuses = connection.execute(
            text("SELECT id, bonus_balance::text, bonus_reserved::text FROM v5_accounts")
        ).all()
        bonus_ledger = connection.scalar(
            text(digest_sql("v5_bonus_ledger", ("id", "account_id", "operation", "amount")))
        )
    upgrade(restored)
    upgraded = state(restored)
    assert_preserved(upgraded)
    moved = upgraded["moved"]
    for account_id, row in moved["accounts"].items():
        balance, referral, credit, reserved, currency = row[:5]
        assert balance == expected.get(account_id, 0), account_id
        assert (referral, credit, reserved, currency) == (0, "0.000000", "0.000000", "RUB")
    assert moved["ledger"] == [
        [account_id, "adjustment", amount, None, "credit_balance", TRANSFER_COMMENT, None]
        for account_id, amount in sorted(expected.items())
    ]
    assert moved["transfers"] == [
        [account_id, account_id, f"balance_transfer:{account_id}", f"{-amount / 100:.6f}", "RUB"]
        for account_id, amount in sorted(expected.items())
    ]
    assert json.loads(moved["setting"]) == {"value": "true"}
    assert set(moved["new_rows"].values()) == {0}
    with restored.connect() as connection:
        # Every journal still adds up to its balance.
        assert not connection.execute(
            text(
                "SELECT a.id FROM v5_accounts a"
                " LEFT JOIN (SELECT account_id, sum(amount_kop) AS total FROM v5_balance_ledger"
                " GROUP BY account_id) b ON b.account_id = a.id"
                " LEFT JOIN (SELECT account_id, sum(amount) AS total FROM v5_credit_ledger"
                " GROUP BY account_id) c ON c.account_id = a.id"
                " WHERE a.balance_kop <> coalesce(b.total, 0)"
                " OR a.credit_balance <> coalesce(c.total, 0)"
            )
        ).all()
        # Bonuses are not touched.
        assert sorted(
            connection.execute(
                text("SELECT id, bonus_balance::text, bonus_reserved::text FROM v5_accounts")
            ).all()
        ) == sorted(bonuses)
        assert bonus_ledger == connection.scalar(
            text(digest_sql("v5_bonus_ledger", ("id", "account_id", "operation", "amount")))
        )
        assert (
            connection.scalar(text("SELECT count(*) FROM v5_bonus_ledger WHERE kind IS NOT NULL"))
            == 0
        )
    upgrade(restored)
    assert state(restored) == upgraded, "a repeated upgrade changes nothing"


TRANSFER_COMMENT = "Денежный остаток перенесён в основной баланс при обновлении до 3.0.0"


@pytest.mark.parametrize(
    ("change", "shown"),
    [
        ("UPDATE v5_accounts SET credit_currency = 'USD' WHERE id = 2", "#2"),
        ("UPDATE v5_accounts SET credit_reserved = 10 WHERE id = 4", "#4"),
        ("UPDATE v5_accounts SET credit_balance = 120.505 WHERE id = 2", "#2"),
        ("UPDATE v5_accounts SET credit_balance = -1 WHERE id = 3", "#3"),
    ],
    ids=["not_rub", "reserved", "part_of_a_kopeck", "negative"],
)
def test_upgrade_stops_before_any_change_on_a_credit_it_cannot_move(restored, change, shown):
    with restored.begin() as connection:
        connection.execute(text(change))
    before = state(restored)
    with pytest.raises(RuntimeError, match="credit_balance") as raised:
        upgrade(restored)
    assert shown in str(raised.value)
    after = state(restored)
    assert after == before and after["revision"] == "shop_0023"
    with restored.connect() as connection:
        assert connection.scalar(text("SELECT to_regclass('v5_balance_ledger')")) is None
