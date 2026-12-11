"""`ScreenBackend` over the standalone ports on Postgres (tests/core/screens/fixture.py).

Each shop is a fresh installation of `StandaloneHarness` with the clock at the snapshots'
`NOW`; the standard tariffs are replaced by the snapshot tariffs, the documents point at the
snapshot URLs and subscriptions are engine rows, as the running bot keeps them.

Two stand-ins, for the engine paths that need the panel provider of a production `Commerce`
(the harness runs a local test one):

- «Сбросить ссылку» of a subscription the panel knows goes through the engine's
  `credential_rotate`: `LinkResetStandIn` only checks the owner and records the request
  (engine path: tests/standalone/test_store_new_link.py);
- removing devices goes through the engine's moderated `revoke_devices`, which answers
  «queued»: `PanelStandIn` deletes in the fake panel through the port's direct path, as the
  worker would, and answers "pending" as production does (engine path:
  tests/standalone/test_store_devices.py).
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

from core.screens.fixture import NOW, TARIFFS, SubscriptionSeed
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from shop_bot.standalone.compose import AppParts, standalone_app
from vless_shopbot_core.errors import NotFound
from vless_shopbot_core.models import ShopScope, SubscriptionExtras
from vless_shopbot_core.ports import PanelBackend, Subscriptions
from vless_shopbot_infrastructure.db import (
    Account,
    Order,
    PanelObservation,
    Product,
    Setting,
    take_subscription_seq,
)
from vless_shopbot_infrastructure.db import Subscription as SubscriptionRow

from ..databases import Postgres
from ..harness import ManualClock, StandaloneHarness

SQUADS = {
    "standard": "00000000-0000-4000-8000-00000000c001",
    "universal": "00000000-0000-4000-8000-00000000c002",
}


class StandaloneScreens:
    """The snapshot shop as a standalone installation."""

    def __init__(self, postgres: Postgres):
        self.harness = StandaloneHarness(postgres, ManualClock(NOW))

    async def new_shop(self) -> ShopScope:
        scope = await self.harness.new_shop()
        with self.harness.shop(scope).db.transaction() as session:
            session.execute(delete(Product))
            for tariff in TARIFFS:
                first = tariff.options[0]
                periods = [
                    {
                        "days": o.days,
                        "months": o.months,
                        "discount_percent": str(o.discount_percent),
                    }
                    for o in tariff.options
                ]
                session.add(
                    Product(
                        id=tariff.id,
                        code=tariff.id,
                        name=tariff.title,
                        description=tariff.description or "",
                        tier_level=tariff.tier_level,
                        price=Decimal(first.price_kop or 0) / 100 / first.months,
                        currency="RUB",
                        included_devices=tariff.devices.included,
                        extra_device_price=Decimal(tariff.devices.extra_price_kop or 0) / 100,
                        internal_squad_uuid=SQUADS[tariff.id],
                        presentation={"periods": periods, "sort_order": tariff.tier_level},
                    )
                )
        shop = self.harness.shop(scope)
        built = self.harness.backends(scope)
        shop.built = replace(
            built,
            subscriptions=LinkResetStandIn(built.subscriptions),
            panel=PanelStandIn(built.panel),
        )
        return scope

    def app_parts(self, s: ShopScope) -> AppParts:
        """The standalone parts of the bot (row 3.7), without a runtime: no admin router."""
        return standalone_app(self.harness.shop(s).ctx)

    async def set_legal(self, s: ShopScope, urls: dict[str, str]) -> None:
        names = {"offer": urls["terms"], "privacy": urls["policy"]}
        with self.harness.shop(s).db.transaction() as session:
            row = session.get(Setting, "legal")
            assert row is not None, "the store seed publishes documents"
            documents = [
                {**document, "version": "1", "url": names[document["document_type"]]}
                for document in row.value["documents"]
            ]
            row.value = {**row.value, "documents": documents}

    async def add_subscription(
        self, s: ShopScope, customer_id: str, sub: SubscriptionSeed
    ) -> str | None:
        values = dict(
            id=sub.id,
            account_id=int(customer_id),
            product_id=sub.tariff_id,
            name=sub.name,
            status="active",
            expires_at=sub.expires_at,
            devices_limit=sub.device_limit or None,
            connection_url=sub.url,
        )
        with self.harness.shop(s).db.transaction() as session:
            if hasattr(SubscriptionRow, "seq"):  # shop_0028: «подписка #N» per customer
                # The engine's counter, so a subscription bought later gets the next number.
                values["seq"] = take_subscription_seq(session, int(customer_id))
            try:
                with session.begin_nested():
                    session.add(SubscriptionRow(**values))
            except IntegrityError as error:
                if "uq_subscription_account" in str(error.orig):
                    return "the engine keeps one subscription per account (uq_subscription_account)"
                raise
        return None

    async def latest_payment_id(self, s: ShopScope) -> str | None:
        with self.harness.shop(s).db.transaction() as session:
            return session.scalar(select(Order.id).order_by(Order.created_at.desc()).limit(1))

    async def add_device(self, s: ShopScope, subscription_id: str, hwid: str, model: str) -> None:
        """The fake panel lists the device with this `deviceModel`, as Remnawave reports it."""
        await self.harness.add_device(s, subscription_id, hwid)
        shop = self.harness.shop(s)
        with shop.db.transaction() as session:
            user_id = session.get(SubscriptionRow, subscription_id).panel_user_id
        device = next(d for d in shop.remnawave.devices[user_id] if d["hwid"] == hwid)
        device["deviceModel"] = model

    async def report_panel(
        self, s: ShopScope, subscription_id: str, report: SubscriptionExtras
    ) -> None:
        """A panel observation row, as the provisioning worker writes it after reading the user."""
        with self.harness.shop(s).db.transaction() as session:
            session.add(
                PanelObservation(
                    subscription_id=subscription_id,
                    kind="user",
                    resource_id=f"screens:{subscription_id}",
                    status="ACTIVE",
                    traffic_bytes=report.traffic_bytes,
                    traffic_limit_bytes=report.traffic_limit_bytes,
                    observed_at=report.observed_at,
                )
            )

    async def block_unlink(self, s: ShopScope, customer_id: str) -> None:
        """The owner's moderation ban on removing devices (`v5_accounts.unlink_blocked`)."""
        with self.harness.shop(s).db.transaction() as session:
            session.get(Account, int(customer_id)).unlink_blocked = True

    def close(self) -> None:
        self.harness.close()


class LinkResetStandIn:
    """`Subscriptions` of the installation with a stand-in for the engine's link rotation."""

    def __init__(self, inner: Subscriptions):
        self.inner = inner
        self.link_resets: list[tuple[str, str]] = []

    async def list(self, s, customer_id):
        return await self.inner.list(s, customer_id)

    async def get(self, s, customer_id, subscription_id):
        return await self.inner.get(s, customer_id, subscription_id)

    async def connection(self, s, customer_id, subscription_id):
        return await self.inner.connection(s, customer_id, subscription_id)

    async def start_trial(self, s, customer_id, request_key):
        return await self.inner.start_trial(s, customer_id, request_key)

    async def request_new_link(self, s, customer_id, subscription_id, request_key):
        if await self.inner.get(s, customer_id, subscription_id) is None:
            raise NotFound()
        if (subscription_id, request_key) not in self.link_resets:
            self.link_resets.append((subscription_id, request_key))

    async def claim(self, s, customer_id, old_link, request_key):
        return await self.inner.claim(s, customer_id, old_link, request_key)

    async def profile(self, s, customer_id):
        return await self.inner.profile(s, customer_id)


class PanelStandIn:
    """`PanelBackend` of the installation that answers removals as the production engine does."""

    def __init__(self, inner: PanelBackend):
        self.inner = inner

    async def request_sync(self, s, subscription_id):
        await self.inner.request_sync(s, subscription_id)

    async def devices(self, s, subscription):
        return await self.inner.devices(s, subscription)

    async def remove_devices(self, s, subscription, hwids, bulk, request_key):
        await self.inner.remove_devices(s, subscription, hwids, bulk, request_key)
        return "pending"
