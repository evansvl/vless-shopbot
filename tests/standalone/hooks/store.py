"""Harness hooks of customers, catalog, subscriptions, promos, storefront, legal (row 2.2).

The standard shop in engine tables: the two tariffs of `testing.data.TARIFFS` as `v5_products`
(with a fake panel squad each, the trial needs one, and the lowest tariff's included devices),
their periods, the shop's own documents in
`v5_settings["legal"]` and the discount policy. All data is made up.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING

from sqlalchemy import select, update

from shop_bot.port.commerce import Commerce
from shop_bot.standalone.store import COMMERCE_KEY
from vless_shopbot_core.models import Promo
from vless_shopbot_core.testing import data
from vless_shopbot_core.testing.contracts import NotApplicable
from vless_shopbot_infrastructure.db import Order, Product, Setting, Subscription
from vless_shopbot_infrastructure.promos import validate_promo

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "store", "2.2"

SQUADS = {
    "base": "00000000-0000-4000-8000-00000000b001",
    "plus": "00000000-0000-4000-8000-00000000b002",
}
LEGAL = {
    "documents": [
        {"document_type": "offer", "version": "1", "url": f"{data.LEGAL_URL}/terms/v1"},
        {"document_type": "privacy", "version": "1", "url": f"{data.LEGAL_URL}/policy/v1"},
    ],
    "contents": {
        kind: [{"type": "paragraph", "children": [{"type": "text", "text": f"Example {kind}."}]}]
        for kind in ("offer", "privacy")
    },
}


OWNER_TG_ID = 100_000_001
"""Telegram id of the shop owner, the actor of owner grants such as the trial (made up)."""


def owner_settings(shop: Shop) -> SimpleNamespace:
    """What the engine reads of the installation's settings on the store's paths."""
    return SimpleNamespace(
        owner_id=str(OWNER_TG_ID),
        application_instance=shop.scope.shop_id,
        panel_subscription_allowed_hosts=[],
    )


async def seed(shop: Shop) -> None:
    """Tariffs (`testing.data.TARIFFS`), the trial and published documents of the standard shop.

    The installation's `Commerce` is what the runtime builder shares (row 3.1): the application's
    `shop_bot.port.commerce.Commerce`, here a local test one without a runtime policy.
    """
    shop.ctx.extra.setdefault(
        COMMERCE_KEY, Commerce(shop.db, local_test=True, public_settings=owner_settings(shop))
    )
    with shop.db.transaction() as session:
        for tariff in data.TARIFFS:
            first = tariff.options[0]
            monthly = Decimal(first.price_kop or 0) / 100 / first.months
            periods = [
                {"days": o.days, "months": o.months, "discount_percent": str(o.discount_percent)}
                for o in tariff.options
            ]
            session.add(
                Product(
                    id=tariff.id,
                    code=tariff.id,
                    name=tariff.title,
                    tier_level=tariff.tier_level,
                    price=monthly,
                    currency="RUB",
                    # One number of included devices for all tariffs, as the existing tests
                    # expect; tests of other numbers set them (`test_store_gaps.py`).
                    included_devices=data.TARIFFS[0].devices.included,
                    extra_device_price=Decimal(tariff.devices.extra_price_kop or 0) / 100,
                    internal_squad_uuid=SQUADS[tariff.id],
                    presentation={"periods": periods, "sort_order": tariff.tier_level},
                )
            )
        session.add(Setting(key="legal", value=LEGAL))
        row = session.get(Setting, "discounts")  # the settings seed may have written it
        if row is None:
            session.add(
                Setting(key="discounts", value={"cap": "100", "bonus_cap": "100", "promos": []})
            )
        elif "promos" not in row.value:
            row.value = {**row.value, "promos": []}


async def close_sales(shop: Shop) -> None:
    """The storefront stops selling: maintenance on, the web admin's switch."""
    with shop.db.transaction() as session:
        row = session.get(Setting, "maintenance")
        if row is None:
            session.add(Setting(key="maintenance", value={"enabled": True}))
        else:
            row.value = {**row.value, "enabled": True}


async def deactivate_bot(shop: Shop) -> None:
    """Standalone has one bot and no bot directory: nothing to deactivate."""
    raise NotApplicable("standalone has one bot and no bot directory")


async def add_promo(shop: Shop, promo: Promo) -> None:
    """A promo code of the shop without usage limits, as the web admin saves it."""
    values: dict[str, object] = {
        "code": promo.code,
        "reward_type": {"fixed": "fixed_rub"}.get(promo.reward_type, promo.reward_type),
        "audience": promo.audience,
        "enabled": True,
        "ends_at": promo.ends_at.isoformat() if promo.ends_at else None,
    }
    if promo.reward_type == "percent":
        values["percent"] = str(promo.percent)
    if promo.reward_type == "fixed":
        values["amount_rub"] = str(Decimal(promo.amount_kop or 0) / 100)
    if promo.reward_type == "free_days":
        values |= {"reward_days": promo.reward_days, "product_id": promo.tariff_id}
    checked = validate_promo(values)
    with shop.db.transaction() as session:
        row = session.scalar(select(Setting).where(Setting.key == "discounts").with_for_update())
        policy = dict(row.value) if row is not None else {"cap": "100", "bonus_cap": "100"}
        policy["promos"] = [p for p in policy.get("promos", []) if p["code"] != promo.code]
        policy["promos"].append(checked)
        if row is None:
            session.add(Setting(key="discounts", value=policy))
        else:
            row.value = policy


async def lift_device_limit(shop: Shop, subscription_id: str) -> None:
    """`devices_limit` NULL: an import or an old record without a limit (spec 3.3)."""
    with shop.db.transaction() as session:
        sub = session.get(Subscription, subscription_id, with_for_update=True)
        if sub is None:
            raise LookupError(f"no subscription {subscription_id}")
        sub.devices_limit = None
        sub.version += 1


async def reassign_subscription(shop: Shop, subscription_id: str, customer_id: str) -> None:
    """The owner moves a subscription with its orders to another customer (spec 4.4).

    The engine keeps one subscription per account, so the target must have none. Payments keep
    their account: the payer and whose balance was charged stay.
    """
    with shop.db.transaction() as session:
        sub = session.get(Subscription, subscription_id, with_for_update=True)
        if sub is None:
            raise LookupError(f"no subscription {subscription_id}")
        sub.account_id = int(customer_id)
        sub.version += 1
        session.execute(
            update(Order)
            .where(Order.subscription_id == subscription_id)
            .values(account_id=int(customer_id))
        )
