"""Link methods with the installation's live engine (row 2.3 with row 2.2's bound quotes).

A live engine (`ApplicationPolicy`) prices a paid order only for a method of its
`payment_methods` row and binds the quote to it: `open` uses the quote's method, and
`methods` offers only what the engine accepts.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from shop_bot.port.commerce import Commerce as PortCommerce
from shop_bot.port.models import Checkout
from shop_bot.port.settings import ApplicationPolicy
from shop_bot.standalone.store import COMMERCE_KEY
from vless_shopbot_core.errors import Stale
from vless_shopbot_core.models import MessageRef, PaymentRequest
from vless_shopbot_core.testing.contracts._support import customer, key, new_quote
from vless_shopbot_infrastructure.db import Setting

NOTICE = MessageRef(chat_id=1, message_id=1)


def engine_methods(*names: str) -> dict:
    return {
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
            for name in names
        ],
    }


@pytest.fixture
def production(standalone_harness, monkeypatch):
    """A shop whose engine is the installation's live `Commerce`, with a `payment_methods`
    row; the process-wide provider check of the engine is answered for the fixture."""
    from shop_bot.services import payments

    monkeypatch.setattr(
        payments,
        "payment_methods",
        lambda: dict.fromkeys(("platega", "cryptobot", "telegram_stars"), True),
    )

    async def new_shop(*names: str):
        h = standalone_harness
        s = await h.new_shop()
        shop = h.shop(s)
        settings = SimpleNamespace(
            application_instance=s.shop_id,
            bot_token=f"{s.tg_bot_id}:example-token",
            panel_base_url="https://panel.example",
            payment_checkout_hosts={},
        )
        shop.ctx.extra[COMMERCE_KEY] = PortCommerce(
            shop.db, runtime_policy=ApplicationPolicy(settings, shop.db)
        )
        with shop.db.transaction() as session:
            session.add(Setting(key="payment_methods", value=engine_methods(*names)))
            marker = session.get(Setting, "application_instance")
            marker.value = {"id": s.shop_id, "source": "sqlite-reviewed-empty-commerce"}
        return h, s, shop

    return new_shop


async def test_open_takes_the_method_the_quote_is_bound_to(production):
    h, s, shop = await production("platega", "cryptobot", "telegram_stars")
    b = h.backends(s)
    c = await customer(h, s)
    assert [m.id for m in await b.merchant.methods(s)] == ["platega", "cryptobot"]
    quote = await new_quote(b, s, c.id, method="merchant", merchant_method="cryptobot")
    request = PaymentRequest(request_key=key(s), quote_id=quote.id, method="merchant")
    payment = await b.payments.open(s, c.id, request)  # no method given: the quote's
    assert payment.amount_kop == quote.total_kop
    with shop.db.transaction() as session:
        assert session.get(Checkout, payment.id).provider == "cryptobot"
    state = await b.merchant.request_invoice(s, payment.id, NOTICE)
    assert state.status == "ready" and shop.providers.calls[-1].host == "pay.crypt.bot"
    same = PaymentRequest(
        request_key=key(s), quote_id=quote.id, method="merchant", merchant_method="cryptobot"
    )
    assert (await b.payments.open(s, c.id, same)).id == payment.id
    other = await new_quote(b, s, c.id, method="merchant", merchant_method="cryptobot")
    wrong = PaymentRequest(
        request_key=key(s), quote_id=other.id, method="merchant", merchant_method="platega"
    )
    with pytest.raises(Stale):
        await b.payments.open(s, c.id, wrong)


async def test_methods_are_only_those_the_engine_accepts(production):
    h, s, _ = await production("platega", "telegram_stars")
    b = h.backends(s)
    assert [m.id for m in await b.merchant.methods(s)] == ["platega"]
    assert all(m.min_kop == 100 for m in await b.merchant.methods(s))


async def test_a_live_engine_without_its_methods_row_offers_none(production):
    h, s, shop = await production("platega")
    with shop.db.transaction() as session:
        session.delete(session.get(Setting, "payment_methods"))
    assert await h.backends(s).merchant.methods(s) == []
