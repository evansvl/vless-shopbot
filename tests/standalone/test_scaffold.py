"""The standalone scaffold itself: assembly of `Backends`, the harness and the race helper."""

import sys
import time
from datetime import timedelta
from types import ModuleType
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.pool import NullPool

from shop_bot.standalone import (
    MODULES,
    NotYetImplemented,
    StandaloneContext,
    build_backends,
    is_stub,
)
from vless_shopbot_core.errors import TemporaryFailure
from vless_shopbot_core.models import ShopScope, TgUser
from vless_shopbot_core.testing.fakes import MemoryPlatform
from vless_shopbot_infrastructure.db import Database, Setting

from .harness import ACCOUNT_ID_RANGE
from .races import race, race_sync

SCOPE = ShopScope(shop_id="instance", bot_id="shop", bot_code="std001", tg_bot_id=7_100_000_001)


def context() -> StandaloneContext:
    # The store needs the installation's Commerce, which the runtime builder shares (row 3.1).
    extra = {"store.commerce": MagicMock()}
    return StandaloneContext(db=MagicMock(spec=Database), scope=SCOPE, env={}, extra=extra)


async def test_missing_modules_are_stubs_that_raise_not_yet_implemented(monkeypatch):
    for module in MODULES:
        monkeypatch.setitem(sys.modules, f"shop_bot.standalone.{module.name}", None)
    ctx = context()
    b = build_backends(ctx)
    assert b.clock is ctx.clock
    assert is_stub(b.customers) and is_stub(ctx.port("settings_editor"))
    with pytest.raises(NotYetImplemented, match=r"standalone\.store \(plan row 2\.2\)"):
        await b.customers.touch(SCOPE, TgUser(id=1), None)


def test_factories_fill_their_ports(monkeypatch):
    platform = MemoryPlatform()
    for module in MODULES:
        fake = ModuleType(module.name)
        count = len(module.ports)
        fake.make = lambda ctx, count=count: platform if count == 1 else (platform,) * count
        monkeypatch.setitem(sys.modules, f"shop_bot.standalone.{module.name}", fake)
    ctx = context()
    b = build_backends(ctx)
    assert b.payments is platform and b.legal is platform and b.support_desk is platform
    assert ctx.port("settings_editor") is platform and ctx.port("panel") is platform


def test_factory_with_wrong_shape_is_refused(monkeypatch):
    fake = ModuleType("payments")
    fake.make = lambda ctx: object()
    monkeypatch.setitem(sys.modules, "shop_bot.standalone.payments", fake)
    with pytest.raises(TypeError, match="payments.make must return"):
        build_backends(context())


async def test_each_shop_is_its_own_database(standalone_harness, standalone_postgres):
    a, b = await standalone_harness.new_shop(), await standalone_harness.new_shop()
    shops = [standalone_harness.shop(a), standalone_harness.shop(b)]
    assert a.shop_id != b.shop_id and shops[0].database != shops[1].database
    for number, shop in enumerate(shops, start=1):
        with shop.db.transaction() as session:
            marker = session.get(Setting, "application_instance")
            assert marker.value["id"] == shop.scope.shop_id
            next_id = session.scalar(
                text("SELECT nextval(pg_get_serial_sequence('v5_accounts','id'))")
            )
            assert next_id == number * ACCOUNT_ID_RANGE
    names = [shop.database for shop in shops]
    standalone_harness.close()
    assert not set(names) & set(standalone_postgres.created)


async def test_fail_next_raises_once_before_the_port(standalone_harness):
    s = await standalone_harness.new_shop()
    b = standalone_harness.backends(s)
    await standalone_harness.fail_next(s, "touch")
    with pytest.raises(TemporaryFailure):
        await b.customers.touch(s, TgUser(id=1), None)
    reached = await b.customers.touch(s, TgUser(id=1), None)  # the next call reaches the port
    assert reached.tg_user_id == 1
    before = b.clock.now()
    await standalone_harness.advance(timedelta(days=1))
    assert b.clock.now() - before == timedelta(days=1)


def _sleep_on(engine):
    with engine.connect() as connection:
        return connection.execute(select(text("pg_backend_pid()"), text("pg_sleep(0.3)"))).one()[0]


def test_race_sync_overlaps_on_separate_connections(standalone_database):
    engine = create_engine(standalone_database, poolclass=NullPool)
    started = time.monotonic()
    outcomes = race_sync(lambda: _sleep_on(engine), lambda: _sleep_on(engine))
    assert time.monotonic() - started < 0.55
    assert all(o.ok for o in outcomes)
    assert outcomes[0].value != outcomes[1].value
    engine.dispose()


async def test_race_runs_coroutines_concurrently_and_keeps_errors(standalone_database):
    engine = create_engine(standalone_database, poolclass=NullPool)

    async def sleeper():
        return _sleep_on(engine)

    async def failing():
        raise ValueError("example")

    started = time.monotonic()
    first, second, third = await race(sleeper, sleeper, failing)
    assert time.monotonic() - started < 0.55
    assert first.ok and second.ok and first.value != second.value
    assert isinstance(third.error, ValueError)
    with pytest.raises(ValueError):
        third.unwrap()
    engine.dispose()
