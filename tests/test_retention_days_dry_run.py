"""Read-only dry run of panel deletion and the pre-update SQL.

SQLite as in test_shipap_background_jobs.py; the real RetentionService decision runs. The
verified expiry horizon is a stand-in (the stored expiry), and the scope proof is either a
stand-in or the dry run's own read-only production proof. The PostgreSQL part runs only with
SHOPBOT_TEST_POSTGRES_URL (a disposable shopbot_test_* database), like test_port_postgres.py.
"""

import csv
import io
import os
import re
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import test_shipap_background_jobs as background
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from test_shipap_background_jobs import BINDING

from vless_shopbot_infrastructure import panel_entitlements
from vless_shopbot_infrastructure import retention_dry_run as dry_run
from vless_shopbot_infrastructure.commerce import Commerce
from vless_shopbot_infrastructure.db import (
    Account,
    Audit,
    Base,
    Database,
    Job,
    Notification,
    Setting,
    Subscription,
    now,
)
from vless_shopbot_infrastructure.retention import RetentionService

jobs = background.jobs  # the shared SQLite fixture: account 7 with expired "sub-expired"
README = Path(__file__).resolve().parents[1] / "README.md"


def add_subscription(db, account, sid, expired_ago, *, username=None, bound=True, **settings):
    with db.transaction() as session:
        session.add(Account(id=account, telegram_id=10_000 + account, telegram_username=username))
        session.flush()
        session.add(
            Subscription(
                id=sid,
                account_id=account,
                name="VPN " + sid,
                status="expired",
                expires_at=now() - expired_ago,
                devices_limit=1,
                panel_user_id=account if bound else None,
                short_uuid=f"short-uuid-{account:012}" if bound else None,
            )
        )
        for key, value in settings.items():
            session.add(Setting(key=key, value=value))


@pytest.fixture
def shop(jobs, monkeypatch):
    """Due, held for now (an open background job), kept (dispute), not yet due, archived, unbound."""
    with jobs.db.transaction() as session:
        session.get(Subscription, "sub-expired").expires_at = now() - timedelta(days=40)
        session.get(Account, 7).telegram_username = "due_user"
    add_subscription(jobs.db, 8, "sub-held", timedelta(days=20))
    with jobs.db.transaction() as session:
        session.add(Job(key="contact:sub-held", kind="panel_contact", account_id=8, payload={}))
    add_subscription(jobs.db, 9, "sub-recent", timedelta(days=5), username="recent")
    add_subscription(
        jobs.db, 12, "sub-dispute", timedelta(days=30), **{"dispute:sub-dispute": {"enabled": True}}
    )
    add_subscription(
        jobs.db, 10, "sub-archived", timedelta(days=60), **{"archive:sub-archived": {"x": 1}}
    )
    add_subscription(jobs.db, 11, "sub-unbound", timedelta(days=60), bound=False)
    commerce = Commerce(jobs.db, local_test=True)
    commerce.panel_provider = SimpleNamespace(contract="3.4_id", api_host="panel.example")

    class StandInScope(RetentionService):
        def _owned(self, session, sub):
            return BINDING, {}

    service = StandInScope(commerce, jobs.config)
    monkeypatch.setattr(
        panel_entitlements,
        "verified_service_horizon",
        lambda session, sub, moment: sub.expires_at,
    )
    return SimpleNamespace(db=jobs.db, service=service, config=jobs.config)


def snapshot(db):
    with db.transaction() as session:
        return {
            "settings": sorted(
                (row.key, repr(row.value)) for row in session.scalars(select(Setting))
            ),
            "jobs": session.scalar(select(func.count()).select_from(Job)),
            "audit": session.scalar(select(func.count()).select_from(Audit)),
            "notifications": session.scalar(select(func.count()).select_from(Notification)),
            "versions": sorted(
                session.execute(select(Subscription.id, Subscription.version)).all()
            ),
        }


def dry(shop, argv=(), service="stand-in"):
    out = io.StringIO()
    preview = dry_run.run(
        shop.db,
        dry_run.parse(list(argv)),
        out,
        service=shop.service if service == "stand-in" else service,
    )
    return preview, out.getvalue()


def ids(preview, group):
    return [(row.subscription_id, row.reason) for row in preview.group(group)]


def test_lists_three_groups_and_writes_nothing(shop):
    before = snapshot(shop.db)
    preview, output = dry(shop)
    assert snapshot(shop.db) == before  # no settings, jobs, audit, notices or versions
    assert preview.days == 7  # deletion is off: the preview uses 7 days
    assert ids(preview, dry_run.NOW) == [("sub-expired", "")]
    assert ids(preview, dry_run.LATER) == [("sub-held", "есть незавершённые фоновые задачи")]
    assert ids(preview, dry_run.NEVER) == [("sub-dispute", "подписка ограничена или открыт спор")]
    (row,) = preview.group(dry_run.NOW)
    assert (row.account_id, row.username, row.telegram_id, row.days_since) == (
        7,
        "@due_user",
        "4567",
        40,
    )
    assert output.startswith(
        "Проверка без изменений: удаление через 7 дней после окончания срока.\n"
    )
    now_part, rest = output.split("Удалится позже, когда снимется задержка:")
    later_part, never_part = rest.split("Не удалится, пока причина не устранена:")
    assert "Удалится при включении:" in now_part
    line = r"7\s+@due_user\s+4567\s+Моя подписка \(sub-expired\)\s+\d\d\.\d\d\.\d{4} \d\d:\d\d МСК\s+40"
    assert re.search(line, now_part) and "sub-held" not in now_part
    assert re.search(
        r"8\s+нет\s+10008\s+VPN sub-held \(sub-held\).*\s+20\s+есть незавершённые фоновые задачи",
        later_part,
    )
    assert "sub-dispute" in never_part and "sub-held" not in never_part
    assert output.endswith(
        "Удалится при включении: 1\nУдалится позже: 1\nНе удалится: 1\nСейчас: удаление выключено\n"
    )
    for absent in ("sub-recent", "sub-archived", "sub-unbound", "—"):
        assert absent not in output


def test_every_hold_reason_has_a_group_and_plain_text():
    import inspect

    from vless_shopbot_infrastructure import retention

    source = inspect.getsource(retention.RetentionService)
    reasons = set(re.findall(r'return "([a-z_]+)"', source)) | set(
        re.findall(r'RetentionDecision\(False, "([a-z_]+)"\)', source)
    )
    assert reasons - {"disabled", "fenced"} == set(dry_run.HOLDS)
    temporary = {"payment_unresolved", "payment_unfulfilled", "provider_unresolved"}
    temporary |= {"inbox_unresolved", "job_unresolved", "expiry_unverified"}
    assert {
        code for code, (group, _) in dry_run.HOLDS.items() if group == dry_run.LATER
    } == temporary
    assert all(text and "_" not in text for _, text in dry_run.HOLDS.values())


def test_a_deletion_already_scheduled_is_in_the_first_group(shop):
    with shop.db.transaction() as session:
        session.add(
            Setting(key="subscription_retention", value={"enabled": True, "days_after_expiry": 7})
        )
    # sub-expired, and sub-unbound that only the stand-in scope proof accepts (not listed).
    assert shop.service.schedule_due() == 2
    with shop.db.transaction() as session:
        session.get(Setting, "subscription_retention").value = {
            "enabled": False,
            "days_after_expiry": 7,
        }
        state = session.get(Setting, "retention:sub-expired").value
        assert state["phase"] == "pending"
    preview, _ = dry(shop)
    assert ids(preview, dry_run.NOW) == [("sub-expired", "удаление уже запланировано")]
    assert preview.group(dry_run.NOW)[0].days_since == 40
    with shop.db.transaction() as session:
        row = session.get(Setting, "retention:sub-expired")
        row.value = dict(row.value, phase="review")
        session.get(Job, row.value["job_id"]).payload = dict(row.value)
    preview, _ = dry(shop)
    assert ("sub-expired", "удаление на ручной проверке") in ids(preview, dry_run.NEVER)
    assert preview.group(dry_run.NOW) == []


def test_days_option_and_current_policy_days(shop):
    preview, output = dry(shop, ["--days", "3"])
    assert preview.days == 3
    assert [row.subscription_id for row in preview.group(dry_run.NOW)] == [
        "sub-expired",
        "sub-recent",
    ]
    assert "удаление через 3 дня после окончания срока" in output
    with shop.db.transaction() as session:
        session.add(
            Setting(key="subscription_retention", value={"enabled": True, "days_after_expiry": 30})
        )
    preview, output = dry(shop)
    assert preview.days == 30
    assert [row.subscription_id for row in preview.group(dry_run.NOW)] == ["sub-expired"]
    # sub-held expired 20 days ago: not due under 30 days.
    assert preview.group(dry_run.LATER) == []
    assert output.endswith(
        "Удалится при включении: 1\nУдалится позже: 0\nНе удалится: 1\n"
        "Сейчас: включено, через 30 дней\n"
    )


@pytest.mark.parametrize("value", ["0", "366", "x"])
def test_days_option_rejects_values_outside_1_to_365(value, capsys):
    with pytest.raises(SystemExit):
        dry_run.parse(["--days", value])
    assert "укажите целое число дней от 1 до 365" in capsys.readouterr().err


def test_csv_exports_every_row_with_group_and_reason(shop):
    _, output = dry(shop, ["--csv", "--days", "3"])
    rows = list(csv.reader(io.StringIO(output)))
    assert rows[0] == list(dry_run.CSV_COLUMNS)
    assert [(row[0], row[1], row[2], row[3], row[4], row[7], row[8]) for row in rows[1:]] == [
        (dry_run.NOW, "7", "@due_user", "4567", "sub-expired", "40", ""),
        (dry_run.NOW, "9", "@recent", "10009", "sub-recent", "5", ""),
        (dry_run.LATER, "8", "нет", "10008", "sub-held", "20", "есть незавершённые фоновые задачи"),
        (
            dry_run.NEVER,
            "12",
            "нет",
            "10012",
            "sub-dispute",
            "30",
            "подписка ограничена или открыт спор",
        ),
    ]
    assert rows[1][6].endswith(" МСК")
    assert "Удалится при включении:" not in output


def test_a_write_during_the_dry_run_is_refused_and_rolled_back(shop):
    before = snapshot(shop.db)

    class Writer:
        def queue_decision_in(self, session, sub, moment, policy):
            session.add(Setting(key="dry-run-write", value={}))
            session.flush()

    with pytest.raises(RuntimeError, match="retention_dry_run_write_refused"):
        dry(shop, service=Writer())
    assert snapshot(shop.db) == before


def test_production_scope_proof_is_read_only_and_output_has_no_panel_address(shop):
    # The dry run's own production scope proof (the real RetentionService._owned).
    with shop.db.transaction() as session:
        session.add(Setting(key="application_instance", value={"id": "shop"}))
        session.add(
            Setting(
                key="site:remnawave_base_url",
                value={"value": "https://panel.secret.example/api"},
            )
        )
    before = snapshot(shop.db)
    preview, output = dry(shop, service=None)
    assert snapshot(shop.db) == before
    # No production binding was registered for these test rows: nothing would be deleted.
    assert preview.group(dry_run.NOW) == [] and preview.group(dry_run.LATER) == []
    assert {row.reason for row in preview.rows} == {"привязка к панели не подтверждена"}
    assert "panel.secret" not in output and "https://" not in output


def live_binding(sid, account, *, scope_id="shop", panel_host="panel.example"):
    """The panel_production:<sid> record production writes when it creates the panel user."""
    binding = {
        "scope_id": scope_id,
        "generation": 1,
        "user_id": str(account),
        "uuid": None,
        "origin_nonce": "b" * 32,
        "short_uuid": f"short-uuid-{account:012}",
        "username": f"shop_{account}",
    }
    return {
        "scope_id": scope_id,
        "origin": "new_project_identity",
        "contract": "3.4_id",
        "panel_host": panel_host,
        "subscription_id": sid,
        "environment": "live",
        "account_id": str(account),
        "binding": binding,
        "generation": 1,
        "connection_url": None,
    }


@pytest.mark.parametrize(
    "record, group",
    [
        (live_binding("sub-live", 20), dry_run.NOW),
        (live_binding("sub-live", 20, scope_id="other"), dry_run.NEVER),
        (live_binding("sub-live", 20, panel_host="other.example"), dry_run.NEVER),
    ],
)
def test_production_scope_proof_accepts_a_registered_live_binding(shop, record, group):
    """A broken proof must not make the dry run say «nobody» while real deletion goes ahead."""
    from vless_shopbot_infrastructure.panel_v3 import production_binding_key

    add_subscription(shop.db, 20, "sub-live", timedelta(days=10), username="live_user")
    with shop.db.transaction() as session:
        session.get(Subscription, "sub-live").environment = "live"
        session.add(Setting(key=production_binding_key("sub-live"), value=record))
        session.add(Setting(key="application_instance", value={"id": "shop"}))
        session.add(
            Setting(key="site:remnawave_base_url", value={"value": "https://panel.example/api"})
        )
    before = snapshot(shop.db)
    preview, output = dry(shop, service=None)
    assert snapshot(shop.db) == before
    (row,) = [row for row in preview.rows if row.subscription_id == "sub-live"]
    assert row.group == group
    if group == dry_run.NOW:
        assert (row.username, row.days_since, row.reason) == ("@live_user", 10, "")
        assert "Удалится при включении: 1\n" in output
    else:
        assert row.reason == "привязка к панели не подтверждена"


def test_dry_run_without_an_installed_instance_stops_with_a_message(shop):
    with pytest.raises(SystemExit, match="Бот ещё не настроен"):
        dry(shop, service=None)


# Pre-update SQL


def readme_sql_blocks():
    body = README.read_bytes().decode().replace("\r\n", "\n")
    heading = "### Обновление сборки из ветки `release/v3.0.0`"
    section = body.split(heading, 1)[1].split("\n## ", 1)[0]
    return re.findall(r"<<'SQL'\n(.*?)\nSQL\n", section, re.S)


def test_readme_pre_update_query_is_the_tested_one():
    assert dry_run.pre_update_sql(7) in readme_sql_blocks()
    with pytest.raises(ValueError):
        dry_run.pre_update_sql(0)


def test_pre_update_query_names_existing_tables_and_columns():
    sql = dry_run.pre_update_sql(7)
    aliases = dict(re.findall(r"\b(v5_\w+) (\w+)\b", sql))
    assert aliases == {"v5_subscriptions": "s", "v5_accounts": "a", "v5_settings": "x"}
    for table, alias in aliases.items():
        columns = {column.name for column in Base.metadata.tables[table].columns}
        used = set(re.findall(rf"\b{alias}\.(\w+)", sql))
        assert used and used <= columns, table


def test_readme_turns_deletion_off_with_a_value_the_old_code_accepts():
    from vless_shopbot_infrastructure.retention import RetentionPolicy

    blocks = readme_sql_blocks()
    off = [block for block in blocks if '"enabled": false' in block]
    assert off, blocks
    value = re.search(r"'(\{.*?\})'", off[0]).group(1)
    import json

    assert json.loads(value) == {
        "enabled": False,
        "days_after_expiry": 7,
    }  # early branch builds: Literal[7]
    assert RetentionPolicy.model_validate(json.loads(value)).deletes is False


@pytest.fixture
def postgres():
    configured = os.environ.get("SHOPBOT_TEST_POSTGRES_URL")
    if not configured:
        pytest.skip("Set SHOPBOT_TEST_POSTGRES_URL to a disposable shopbot_test_* database.")
    url = make_url(configured)
    if url.get_backend_name() != "postgresql" or not (url.database or "").startswith(
        "shopbot_test_"
    ):
        pytest.fail("Refusing to run outside a disposable shopbot_test_* database.")
    schema = "test_" + uuid4().hex
    root = create_engine(url, hide_parameters=True)
    with root.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    db = Database.__new__(Database)
    db.engine = create_engine(
        url.update_query_dict({"options": f"-csearch_path={schema}"}), hide_parameters=True
    )
    from sqlalchemy.orm import sessionmaker

    db.sessions = sessionmaker(db.engine, expire_on_commit=False)
    try:
        yield db
    finally:
        db.engine.dispose()
        with root.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        root.dispose()


def test_pre_update_query_and_dry_run_on_postgres(postgres):
    from vless_shopbot_infrastructure.migrations import upgrade

    upgrade(postgres.engine)
    add_subscription(postgres, 1, "old", timedelta(days=9), username="old_user")
    add_subscription(postgres, 2, "recent", timedelta(days=3))
    add_subscription(postgres, 3, "archived", timedelta(days=30), **{"archive:archived": {}})
    add_subscription(postgres, 4, "unbound", timedelta(days=30), bound=False)
    with postgres.engine.connect() as connection:
        rows = connection.execute(text(dry_run.pre_update_sql(7))).mappings().all()
    assert [
        (row["account_id"], row["username"], row["telegram_id"], row["subscription_id"])
        for row in rows
    ] == [(1, "@old_user", 10001, "old")]
    assert rows[0]["days_since_expiry"] == 9 and rows[0]["total"] == 1
    assert re.fullmatch(r"\d\d\.\d\d\.\d{4} \d\d:\d\d", rows[0]["expires_msk"])

    # The dry run's transaction is READ ONLY on PostgreSQL.
    with dry_run.read_only(postgres) as session:
        assert session.execute(text("SHOW transaction_read_only")).scalar() == "on"
        with pytest.raises(Exception, match="read-only"):
            session.execute(text("DELETE FROM v5_settings"))


@pytest.mark.parametrize(
    "value,text",
    [
        ("2026-12-31T21:30:00Z", "01.01.2027 00:30 МСК"),
        ("2026-06-01T09:05:00+05:00", "01.06.2026 07:05 МСК"),
        (None, "Уточняется"),
        ("", "Уточняется"),
        ("2026-12-31T21:30:00", "Уточняется"),
        ("не дата", "Уточняется"),
    ],
)
def test_report_dates_are_moscow_time_or_unknown(value, text):
    # The format of the old bot's dates (row 3.8 moved it here from sunrise_bot.dates).
    assert dry_run._moscow(value) == text
