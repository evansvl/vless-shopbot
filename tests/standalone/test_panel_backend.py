"""Standalone `PanelBackend` on Postgres with the fake Remnawave (plan 3.3 row 2.4, 7.2)."""

from datetime import timedelta
from types import SimpleNamespace

import fakeredis
import httpx
import pytest
from sqlalchemy import select

from shop_bot.port.settings import ApplicationPolicy
from shop_bot.standalone import StandaloneContext, panel
from vless_shopbot_core.errors import DomainError, NotFound, TemporaryFailure
from vless_shopbot_core.models import ShopScope
from vless_shopbot_core.models import Subscription as CoreSubscription
from vless_shopbot_core.settings import InstallSettings
from vless_shopbot_core.settings.schema import PanelInstall
from vless_shopbot_infrastructure.commerce import Commerce
from vless_shopbot_infrastructure.db import Account, Database, Job, Product, Setting, Subscription

from .harness import ManualClock
from .hooks.panel import DevicePanel
from .races import race

SCOPE = ShopScope(
    shop_id="example-instance", bot_id="shop", bot_code="std001", tg_bot_id=7_100_000_001
)
FOREIGN = ShopScope(
    shop_id="other-instance", bot_id="shop", bot_code="std002", tg_bot_id=7_100_000_002
)


def live_commerce(db):
    """The installation's Commerce as the production runtime builds it (`ApplicationPolicy`)."""
    settings = SimpleNamespace(
        application_instance=SCOPE.shop_id,
        bot_token="123456:example-token",
        panel_base_url="https://panel.example",
        payment_checkout_hosts={},
    )
    return Commerce(db, runtime_policy=ApplicationPolicy(settings, db))


class InstallSource:
    """The settings port as far as the panel reads it: `install()`."""

    def __init__(self, install: InstallSettings):
        self.value = install

    async def install(self):
        return self.value, ()


@pytest.fixture
def shop(standalone_database):
    server = DevicePanel()
    db = Database(standalone_database)
    clock = ManualClock()
    ctx = StandaloneContext(
        db=db,
        scope=SCOPE,
        clock=clock,
        redis=fakeredis.FakeRedis(),
        env={},
        panel_transport=httpx.MockTransport(server.handle),
    )
    install = InstallSettings(
        panel=PanelInstall(url="https://panel.example", token="example-panel-token")
    )
    ctx.ports["settings"] = InstallSource(install)
    ctx.extra[panel.COMMERCE_KEY] = live_commerce(db)
    yield ctx, server, panel.make(ctx)
    db.engine.dispose()


def add_subscription(ctx, *, devices_limit=3, panel_user_id=None, telegram_id=900_001):
    with ctx.db.transaction() as session:
        account = Account(telegram_id=telegram_id, telegram_username="example_user")
        session.add(account)
        product = Product(
            code=f"example-{telegram_id}",
            name="Example",
            tier_level=1,
            price=100,
            currency="RUB",
            included_devices=3,
        )
        session.add(product)
        session.flush()
        sub = Subscription(
            account_id=account.id,
            product_id=product.id,
            status="active",
            expires_at=ctx.clock.now() + timedelta(days=30),
            devices_limit=devices_limit,
            panel_user_id=panel_user_id,
            environment="live",
        )
        session.add(sub)
        session.flush()
        return CoreSubscription(
            id=sub.id,
            seq=1,
            status="active",
            is_trial=False,
            started_at=ctx.clock.now(),
            expires_at=sub.expires_at,
            device_limit=devices_limit or 0,
        )


def syncs(ctx, subscription_id):
    with ctx.db.transaction() as session:
        return session.scalars(
            select(Job).where(
                Job.kind == "provision",
                Job.payload["subscription_id"].as_string() == subscription_id,
            )
        ).all()


async def test_request_sync_queues_one_provision_job_for_the_current_version(shop):
    ctx, _, port = shop
    sub = add_subscription(ctx)
    await port.request_sync(SCOPE, sub.id)
    await port.request_sync(SCOPE, sub.id)
    [job] = syncs(ctx, sub.id)
    with ctx.db.transaction() as session:
        row = session.get(Subscription, sub.id)
        assert (row.version, row.status) == (2, "provisioning_pending")
    assert job.state == "pending" and job.payload["version"] == 2
    assert job.payload["subscription_id"] == sub.id and job.account_id == row.account_id
    # The production worker runs only jobs of its scope (`Provisioning.run_jobs`).
    assert job.payload["scope_id"] == SCOPE.shop_id


async def test_without_the_live_commerce_nothing_is_queued(shop):
    ctx, _, port = shop
    sub = add_subscription(ctx)
    del ctx.extra[panel.COMMERCE_KEY]
    with pytest.raises(panel.PanelConfigurationError, match="store.commerce"):
        await port.request_sync(SCOPE, sub.id)
    ctx.extra[panel.COMMERCE_KEY] = Commerce(ctx.db)  # neither live nor local_test
    with pytest.raises(panel.PanelConfigurationError, match="neither live"):
        await port.request_sync(SCOPE, sub.id)
    assert syncs(ctx, sub.id) == []


@pytest.mark.parametrize(
    "key, value, code",
    [
        ("archive:{sid}", {"phase": "archived"}, "subscription_cleanup_pending"),
        ("retention:{sid}", {"phase": "pending"}, "subscription_cleanup_pending"),
        ("maintenance", {"enabled": True}, "maintenance"),
    ],
    ids=["archive", "cleanup", "maintenance"],
)
async def test_sync_is_refused_like_the_owner_sync(shop, key, value, code):
    """An archive or cleanup marker, even one that no longer reads, fences the subscription."""
    ctx, _, port = shop
    sub = add_subscription(ctx)
    with ctx.db.transaction() as session:
        session.add(Setting(key=key.format(sid=sub.id), value=value))
    with pytest.raises(DomainError) as caught:
        await port.request_sync(SCOPE, sub.id)
    assert caught.value.code == code
    assert syncs(ctx, sub.id) == []
    with ctx.db.transaction() as session:
        assert session.get(Subscription, sub.id).version == 1


async def test_sync_without_confirmed_rights_is_refused(shop):
    ctx, _, port = shop
    sub = add_subscription(ctx)
    with ctx.db.transaction() as session:
        session.get(Subscription, sub.id).product_id = None
    with pytest.raises(DomainError) as caught:
        await port.request_sync(SCOPE, sub.id)
    assert caught.value.code == "rights_unverified" and syncs(ctx, sub.id) == []


async def test_request_sync_after_the_job_ran_queues_a_new_one(shop):
    ctx, _, port = shop
    sub = add_subscription(ctx)
    await port.request_sync(SCOPE, sub.id)
    with ctx.db.transaction() as session:
        session.scalar(select(Job).where(Job.kind == "provision")).state = "done"
    await port.request_sync(SCOPE, sub.id)
    assert sorted(j.payload["version"] for j in syncs(ctx, sub.id)) == [2, 3]


async def test_a_superseded_job_does_not_count_as_queued(shop):
    ctx, _, port = shop
    sub = add_subscription(ctx)
    await port.request_sync(SCOPE, sub.id)
    with ctx.db.transaction() as session:
        session.get(Subscription, sub.id).version += 1  # another change bumped the version
    await port.request_sync(SCOPE, sub.id)
    assert len(syncs(ctx, sub.id)) == 2


async def test_concurrent_requests_queue_one_job(shop):
    ctx, _, port = shop
    sub = add_subscription(ctx)
    outcomes = await race(
        lambda: port.request_sync(SCOPE, sub.id), lambda: port.request_sync(SCOPE, sub.id)
    )
    assert all(o.ok for o in outcomes), outcomes
    assert len(syncs(ctx, sub.id)) == 1


async def test_unknown_or_foreign_subscription_is_not_found(shop):
    ctx, _, port = shop
    sub = add_subscription(ctx)
    with pytest.raises(NotFound):
        await port.request_sync(SCOPE, "missing-subscription")
    with pytest.raises(NotFound):
        await port.request_sync(FOREIGN, sub.id)
    with pytest.raises(NotFound):
        await port.devices(FOREIGN, sub)
    assert syncs(ctx, sub.id) == []


async def test_devices_are_listed_and_removed_in_the_panel(shop):
    ctx, server, port = shop
    sub = add_subscription(ctx, panel_user_id=41)
    server.add_device(41, "example-hwid-1", platform="iOS")
    server.add_device(41, "example-hwid-2")
    devices = await port.devices(SCOPE, sub)
    assert [(d.hwid, d.platform, d.model) for d in devices] == [
        ("example-hwid-1", "iOS", "Example Phone"),
        ("example-hwid-2", "Android", "Example Phone"),
    ]
    assert devices[0].created_at is not None
    # Without a panel provider the port deletes directly (row 3.3).
    assert await port.remove_devices(SCOPE, sub, ["example-hwid-1"], False, "tg:shop:1") == "done"
    assert await port.remove_devices(SCOPE, sub, ["example-hwid-1"], False, "tg:shop:1") == "done"
    assert [d.hwid for d in await port.devices(SCOPE, sub)] == ["example-hwid-2"]
    deletes = [call for call in server.calls if call[1].endswith("/delete")]
    assert deletes == [
        ("POST", "/api/hwid/devices/delete", {"userId": 41, "hwid": "example-hwid-1"})
    ]


async def test_no_devices_without_limit_or_panel_user(shop):
    ctx, server, port = shop
    unlimited = add_subscription(ctx, devices_limit=None, panel_user_id=42, telegram_id=900_002)
    unbound = add_subscription(ctx, telegram_id=900_003)
    server.add_device(42, "example-hwid-3")
    assert await port.devices(SCOPE, unlimited) == []
    assert await port.devices(SCOPE, unbound) == []
    assert (
        await port.remove_devices(SCOPE, unbound, ["example-hwid-3"], False, "tg:shop:2") == "done"
    )
    assert server.calls == []


async def test_panel_outage_is_temporary(shop):
    ctx, server, port = shop
    sub = add_subscription(ctx, panel_user_id=43)
    server.add_device(43, "example-hwid-4")
    server.fail_devices = True
    with pytest.raises(TemporaryFailure):
        await port.devices(SCOPE, sub)
    with pytest.raises(TemporaryFailure):
        await port.remove_devices(SCOPE, sub, ["example-hwid-4"], False, "tg:shop:3")
    server.fail_devices = False
    assert [d.hwid for d in await port.devices(SCOPE, sub)] == ["example-hwid-4"]


async def test_panel_without_address_is_a_clear_error(shop):
    ctx, _, port = shop
    sub = add_subscription(ctx, panel_user_id=44)
    ctx.ports["settings"] = InstallSource(InstallSettings())
    with pytest.raises(DomainError) as caught:
        await port.devices(SCOPE, sub)
    assert caught.value.code == "panel_not_configured"


async def test_the_client_follows_a_new_panel_address(shop):
    ctx, server, port = shop
    sub = add_subscription(ctx, panel_user_id=45)
    await port.devices(SCOPE, sub)
    first = ctx.extra[panel.CLIENT_KEY][1]
    ctx.ports["settings"] = InstallSource(
        InstallSettings(panel=PanelInstall(url="https://panel2.example", token="other-token"))
    )
    await port.devices(SCOPE, sub)
    second = ctx.extra[panel.CLIENT_KEY][1]
    assert second is not first and first.client.is_closed
    assert str(second.client.base_url) == "https://panel2.example/api/"


async def test_the_owners_ban_refuses_removal(shop):
    ctx, server, port = shop
    sub = add_subscription(ctx, panel_user_id=45)
    server.add_device(45, "example-hwid-5")
    with ctx.db.transaction() as session:
        account = session.scalar(select(Account).where(Account.telegram_id == 900_001))
        account.unlink_blocked = True
    with pytest.raises(DomainError) as caught:
        await port.remove_devices(SCOPE, sub, ["example-hwid-5"], False, "tg:shop:4")
    assert caught.value.code == "device_unlink_blocked"
    assert [d.hwid for d in await port.devices(SCOPE, sub)] == ["example-hwid-5"]
