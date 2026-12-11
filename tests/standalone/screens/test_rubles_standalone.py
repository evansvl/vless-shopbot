"""The rubles property of tests/core/test_money_rubles_bot.py on standalone Postgres (row 3.5).

Each example is a new installation database, so it runs fewer examples than the memory one.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

from core.test_money_rubles_bot import rubles_of
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import update

from vless_shopbot_core.models import ShopScope
from vless_shopbot_infrastructure.db import Product

from .backend import StandaloneScreens


class PricedScreens(StandaloneScreens):
    """The snapshot shop with the standard tariff at `price_kop` a month."""

    def __init__(self, postgres, price_kop: int):
        super().__init__(postgres)
        self.price_kop = price_kop

    async def new_shop(self) -> ShopScope:
        scope = await super().new_shop()
        with self.harness.shop(scope).db.transaction() as session:
            session.execute(
                update(Product)
                .where(Product.id == "standard")
                .values(price=Decimal(self.price_kop) / 100)
            )
        return scope


@settings(
    max_examples=12, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(st.integers(min_value=100, max_value=10_000_000))
def test_the_order_asks_exactly_the_rubles_of_the_quote(standalone_postgres, price_kop):
    backend = PricedScreens(standalone_postgres, price_kop)
    try:
        quoted, stored, shown = asyncio.run(rubles_of(backend))
    finally:
        backend.close()
    assert quoted == stored == shown == price_kop
