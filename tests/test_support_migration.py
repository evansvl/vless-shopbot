"""Migration shop_0029 (support tickets, row 3.6a) on the copy of a v3.0.0 database (fca70ae).

Runs only against a disposable shopbot_test_* PostgreSQL database (`SHOPBOT_TEST_POSTGRES_URL`).
"""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from standalone.harness import ManualClock
from test_upgrade_v300 import assert_preserved, restored, state  # noqa: F401

import vless_shopbot_infrastructure.migrations as migrations
from shop_bot.standalone import StandaloneContext
from shop_bot.standalone.support import StandaloneSupportDesk, SupportInbox
from vless_shopbot_core.models import ShopScope
from vless_shopbot_infrastructure.db import Database
from vless_shopbot_infrastructure.migrations import upgrade

TABLES = {"v5_support_counters", "v5_support_tickets", "v5_support_messages"}


def downgrade(engine, revision: str) -> None:
    config = Config()
    config.set_main_option("script_location", str(Path(migrations.__file__).resolve().parent))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, revision)


def tables(engine) -> set[str]:
    return set(inspect(engine).get_table_names()) & TABLES


async def test_shop_0029_adds_empty_tables_that_take_tickets_and_drops_them_on_downgrade(
    restored,  # noqa: F811
):
    upgrade(restored)
    assert tables(restored) == TABLES
    assert_preserved(state(restored))
    with restored.connect() as connection:
        for table in TABLES:
            assert connection.scalar(text(f"SELECT count(*) FROM {table}")) == 0
        account = connection.scalar(
            text("SELECT id FROM v5_accounts WHERE telegram_id IS NOT NULL ORDER BY id LIMIT 1")
        )
        threads = connection.scalar(text("SELECT to_regclass('support_threads')"))
    assert threads is None, "the old support topics live in SQLite and are not created here"
    db = Database(restored.url)
    try:
        scope = ShopScope(shop_id="fca70ae", bot_id="shop", bot_code="abc123", tg_bot_id=1)
        env = {"TELEGRAM_BOT_TOKEN": "1234567890:" + "e" * 35}
        ctx = StandaloneContext(db=db, scope=scope, clock=ManualClock(), env=env)
        desk = StandaloneSupportDesk(ctx)
        ticket = await desk.open_or_append(scope, str(account), "Не подключается", None, "k1")
        assert ticket.just_opened and ticket.seq == 1
        SupportInbox(ctx).reply(ticket.id, "Обновите подписку.", "owner")
        assert [t.status for t in await desk.tickets(scope, str(account))] == ["answered"]
    finally:
        db.engine.dispose()
    downgrade(restored, "shop_0028")
    assert tables(restored) == set()
    upgrade(restored)
    assert tables(restored) == TABLES
