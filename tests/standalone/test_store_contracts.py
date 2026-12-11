"""Contracts of the store ports (row 2.2) against a stand-in for payments.

`test_contracts_standalone.py` runs every contract on the real modules, so a contract that buys
a subscription depends on payments (row 2.3) too. Here `Payments` and `MerchantGateway` are
replaced by `StandInPayments`: it places an order for the engine quote of `Catalog.quote` and
fulfils it with the engine's local test payment (`create_order`, `test_pay`), the path the real
payments take without a provider. The main balance (row 2.6) is built on the real payments, so
it is a stub here and its contracts are skipped. The store ports are checked on their own.
"""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from shop_bot.port.commerce import Commerce as PortCommerce
from shop_bot.port.settings import ApplicationPolicy
from shop_bot.standalone import NotYetImplemented, build_backends
from shop_bot.standalone.store import COMMERCE_KEY
from shop_bot.standalone.stubs import stub
from vless_shopbot_core.errors import InvalidInput, NotFound
from vless_shopbot_core.models import MerchantMethod, Payment, QuoteRequest, Settlement
from vless_shopbot_core.ports import Backends, Balance, MerchantGateway, Payments
from vless_shopbot_core.testing.contracts import CONTRACTS, NotApplicable
from vless_shopbot_core.testing.contracts._support import customer, first_option
from vless_shopbot_infrastructure.commerce import Commerce
from vless_shopbot_infrastructure.db import Order, Quote, Setting, Subscription

from .harness import StandaloneHarness, _wrap
from .hooks.store import owner_settings
from .test_contracts_standalone import KNOWN_GAPS

STORE_PORTS = {"Customers", "Catalog", "Subscriptions", "Promos", "Storefront", "Legal"}
KINDS = {"purchase": "purchase", "renew": "renewal", "upgrade": "upgrade", "devices": "devices"}


class StandInMerchant(type(stub(MerchantGateway, "tests", "2.2"))):  # type: ignore[misc]
    async def methods(self, s):
        return [MerchantMethod(id="card", title="Банковская карта", min_kop=10_000)]


class StandInPayments(type(stub(Payments, "tests", "2.2"))):  # type: ignore[misc]
    """`open` and `settle` through the engine's local test orders; nothing else."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.engine = Commerce(ctx.db, local_test=True)

    async def open(self, s, customer_id, request):
        def work() -> Payment:
            order = self.engine.create_order(
                int(customer_id), request.quote_id, request.request_key, "bot"
            )
            with self.ctx.transaction() as session:
                quote = session.get(Quote, order["quote_id"])
                terms = self.ctx.port("legal").current_in(session).terms
                return Payment(
                    id=order["id"],
                    kind=KINDS[quote.snapshot["action"]],  # type: ignore[arg-type]
                    method=request.method,
                    status="pending",
                    payer_tg_user_id=None,
                    created_at=self.ctx.clock.now(),
                    terms=terms,
                    amount_kop=round(float(quote.snapshot["total"]) * 100),
                    quote_id=quote.id,
                )

        return await self.ctx.run(work)

    async def settle(self, s, payment_id, fact):
        def work() -> Settlement:
            with self.ctx.transaction() as session:
                order = session.get(Order, payment_id)
                if order is None:
                    raise NotFound()
                account_id, repeated = order.account_id, order.fulfilled_at is not None
            self.engine.test_pay(account_id, payment_id)
            with self.ctx.transaction() as session:
                order = session.get(Order, payment_id)
                quote = session.get(Quote, order.quote_id)
                return Settlement(
                    payment_id=order.id,
                    state="applied",
                    kind=KINDS[quote.snapshot["action"]],
                    subscription_id=order.subscription_id,
                    grant_end=session.get(Subscription, order.subscription_id).expires_at,
                    repeated=repeated,
                )

        settlement = await self.ctx.run(work)
        await self.ctx.port("panel").request_sync(s, settlement.subscription_id)
        return settlement


class StoreHarness(StandaloneHarness):
    """The standalone harness with stand-ins for the payment ports."""

    def backends(self, s):
        shop = self.shop(s)
        if shop.built is None:
            build_backends(shop.ctx)
            ports: dict[str, Any] = shop.ctx.ports
            ports["payments"] = StandInPayments(shop.ctx)
            ports["merchant"] = StandInMerchant()
            ports["balance"] = stub(Balance, "tests", "2.6")
            wrapped = {
                name: _wrap(port, shop, name)
                for name, port in ports.items()
                if name != "settings_editor"
            }
            shop.built = Backends(**wrapped)
        return shop.built


class ProductionStoreHarness(StoreHarness):
    """The same shops with the installation's Commerce as production builds it.

    `shop_bot.port.commerce.Commerce` with `ApplicationPolicy` (live): its quotes need a bound
    payment method, so the shop has the engine's `payment_methods` row, and the stand-in merchant
    offers an engine provider. The process-wide provider check (`services.payments`) is the
    fixture's; the stand-in still pays as a local test order.
    """

    async def new_shop(self):
        s = await super().new_shop()
        shop = self.shop(s)
        settings = SimpleNamespace(
            application_instance=s.shop_id,
            bot_token=f"{s.tg_bot_id}:example-token",
            panel_base_url="https://panel.example",
            payment_checkout_hosts={},
        )
        shop.ctx.extra[COMMERCE_KEY] = PortCommerce(
            shop.db,
            runtime_policy=ApplicationPolicy(settings, shop.db),
            public_settings=owner_settings(shop),
        )
        with shop.db.transaction() as session:
            session.add(Setting(key="payment_methods", value=PAYMENT_METHODS))
            # As the importer marks a real installation; live promo checks require it.
            marker = session.get(Setting, "application_instance")
            marker.value = {"id": s.shop_id, "source": "sqlite-reviewed-empty-commerce"}
        return s

    def backends(self, s):
        built = super().backends(s)
        self.shop(s).ctx.ports["merchant"] = ProductionMerchant()
        return built


class ProductionMerchant(StandInMerchant):
    async def methods(self, s):
        return [
            MerchantMethod(id="platega", title="Platega", min_kop=10_000),
            MerchantMethod(id="cryptobot", title="CryptoBot", min_kop=10_000),
        ]


ENGINE_METHODS = ("platega", "cryptobot", "telegram_stars")
PAYMENT_METHODS = {
    "version": 1,
    "minimum_subscription_amount": "1.00",
    "methods": [
        {
            "id": name,
            "label": name,
            "provider": name,
            "provider_method": name,
            "discount_percent": "10" if name == "cryptobot" else "0",
            "enabled": True,
            "currencies": ["RUB"],
            "mapping_contract": "gateway-v1",
        }
        for name in ("platega", "cryptobot", "telegram_stars")
    ],
}


@pytest.fixture(params=["local_test", "production"])
def store_harness(request, standalone_postgres, monkeypatch) -> Iterator[StoreHarness]:
    if request.param == "production":
        from shop_bot.services import payments

        monkeypatch.setattr(
            payments, "payment_methods", lambda: dict.fromkeys(ENGINE_METHODS, True)
        )
        harness: StoreHarness = ProductionStoreHarness(standalone_postgres)
    else:
        harness = StoreHarness(standalone_postgres)
    try:
        yield harness
    finally:
        harness.close()


def _marked(item):
    gap = KNOWN_GAPS.get(item.id)
    marks = [pytest.mark.xfail(reason=gap, strict=True)] if gap else []
    return pytest.param(item, id=item.id, marks=marks)


@pytest.mark.parametrize("item", [_marked(c) for c in CONTRACTS if c.port in STORE_PORTS])
async def test_store_contract(item, store_harness):
    try:
        await item.run(store_harness)
    except NotYetImplemented as reason:
        pytest.skip(f"not yet implemented: {reason}")
    except NotApplicable as reason:
        pytest.skip(f"not applicable: {reason}")


async def test_a_link_quote_is_bound_to_the_chosen_method(standalone_postgres, monkeypatch):
    from shop_bot.services import payments

    monkeypatch.setattr(payments, "payment_methods", lambda: dict.fromkeys(ENGINE_METHODS, True))
    h = ProductionStoreHarness(standalone_postgres)
    try:
        s = await h.new_shop()
        b = h.backends(s)
        c = await customer(h, s)
        _, option = await first_option(b, s, c.id)

        def request(**fields):
            return QuoteRequest(purpose="new", option_id=option.id, method="merchant", **fields)

        def bound(quote_id):
            with h.shop(s).db.transaction() as session:
                return session.get(Quote, quote_id).snapshot["payment_method"]["id"]

        first = await b.catalog.quote(s, c.id, request())
        chosen = await b.catalog.quote(s, c.id, request(merchant_method="cryptobot"))
        assert (bound(first.id), bound(chosen.id)) == ("platega", "cryptobot")
        assert chosen.total_kop < first.total_kop, "the chosen method's discount applies"
        assert sum(line.amount_kop for line in chosen.lines) == chosen.total_kop
        with pytest.raises(InvalidInput):
            await b.catalog.quote(s, c.id, request(merchant_method="heleket"))
        with pytest.raises(ValueError):
            QuoteRequest(purpose="new", option_id=option.id, method="stars", merchant_method="x")
    finally:
        h.close()
