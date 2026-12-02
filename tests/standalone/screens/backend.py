"""`ScreenBackend` over the standalone ports on Postgres (tests/core/screens/fixture.py).

Each shop is a fresh installation of `StandaloneHarness` with the clock at the snapshots'
`NOW`; the standard tariffs are replaced by the snapshot tariffs, the documents point at the
snapshot URLs and subscriptions are engine rows, as the running bot keeps them.
"""

from __future__ import annotations

from decimal import Decimal

from core.screens.fixture import NOW, TARIFFS, SubscriptionSeed
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from sunrise_infrastructure.db import Order, Product, Setting
from sunrise_infrastructure.db import Subscription as SubscriptionRow
from vless_shopbot_core.models import ShopScope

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
        return scope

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
                owned = select(func.count()).where(SubscriptionRow.account_id == int(customer_id))
                values["seq"] = (session.scalar(owned) or 0) + 1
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

    def close(self) -> None:
        self.harness.close()
