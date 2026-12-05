"""Rubles through the core bot (row 3.5 review M4, spec 4.5): properties over generated prices.

Each example plays the screens: the quote, «Создать заказ» and the order message. The order
must ask exactly the rubles of the quote the customer saw, and the stored payment holds that
amount. tests/standalone/screens/test_rubles_standalone.py runs `rubles_of` on Postgres.
"""

import asyncio
import re
from dataclasses import replace

from hypothesis import given
from hypothesis import strategies as st

from .screens.fixture import TARIFFS, UID, Fixture
from .screens.runner import open_world
from .screens.test_info_promo import memory_backend, ports, press, screen
from .screens.test_payments import to_quote

prices = st.integers(min_value=100, max_value=10_000_000)
_TOTAL = re.compile(r"Итого: (?:</b>)?([\d  ]+),(\d\d) ₽")


def total_kop(text: str) -> int:
    """The «Итого» of a quote or an order, in kopecks."""
    found = _TOTAL.search(text)
    assert found is not None, text
    whole = re.sub(r"\D", "", found.group(1))
    return int(whole) * 100 + int(found.group(2))


async def rubles_of(backend) -> tuple[int, int, int]:
    """Rubles on the quote screen, in the stored payment and in the order message."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await to_quote(world)
        quoted = total_kop(screen(world)[0])
        await press(world, "Создать заказ")
        payment_id = await world.backend.latest_payment_id(world.scope)
        payment = await ports(world).payments.for_payer(world.scope, payment_id, UID)
        assert payment is not None and payment.method == "merchant"
        return quoted, payment.amount_kop, total_kop(screen(world)[0])
    finally:
        await world.close()


def rubles_world(price_kop: int):
    standard, universal = TARIFFS
    options = tuple(replace(o, price_kop=price_kop * o.months) for o in standard.options)
    return memory_backend(tariffs=(replace(standard, options=options), universal))


@given(prices)
def test_the_order_asks_exactly_the_rubles_of_the_quote(price_kop):
    quoted, stored, shown = asyncio.run(rubles_of(rubles_world(price_kop)))
    assert quoted == stored == shown == price_kop
