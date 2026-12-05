"""Stars through the core bot (row 3.5, spec 4.5): properties over generated prices.

Each example plays the screens on the memory backend: the quote, «Создать заказ» and the
invoice the bot sends. The invoice must ask exactly the stars of the quote the customer saw.
"""

import asyncio
from dataclasses import replace

from hypothesis import given
from hypothesis import strategies as st

from .screens.fixture import TARIFFS, UID, Fixture
from .screens.runner import open_world
from .screens.test_info_promo import memory_backend, ports, press, screen
from .screens.test_payments import invoices, to_quote

prices = st.integers(min_value=1, max_value=100_000)


def stars_world(price_stars: int, rubles: bool):
    standard, universal = TARIFFS
    options = tuple(
        replace(o, price_stars=price_stars, price_kop=o.price_kop if rubles else None)
        for o in standard.options
    )
    return memory_backend(tariffs=(replace(standard, options=options), universal))


async def invoice_of(price_stars: int, rubles: bool) -> tuple[int, int, int]:
    """Stars on the quote screen, in the stored payment and in the invoice."""
    world = await open_world(stars_world(price_stars, rubles), Fixture(subscriptions=False))
    try:
        await to_quote(world, "Звёзды Telegram")
        quoted = int(screen(world)[0].split("Итого: </b>", 1)[1].split(" ⭐", 1)[0])
        await press(world, "Создать заказ")
        payment_id = await world.backend.latest_payment_id(world.scope)
        payment = await ports(world).payments.for_payer(world.scope, payment_id, UID)
        [invoice] = invoices(world)
        assert invoice.payload == payment.id and invoice.currency == "XTR"
        [price] = invoice.prices
        return quoted, payment.amount_stars, price.amount
    finally:
        await world.close()


@given(prices, st.booleans())
def test_the_invoice_asks_exactly_the_stars_of_the_quote(price_stars, rubles):
    quoted, stored, invoiced = asyncio.run(invoice_of(price_stars, rubles))
    assert quoted == stored == invoiced == price_stars
