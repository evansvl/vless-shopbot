"""Row 3.5 flows of tests/core/screens/test_payments.py on standalone Postgres."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from core.screens.fixture import Fixture
from core.screens.runner import open_world
from core.screens.test_info_promo import ports
from core.screens.test_payments import (
    documents_commands_flow,
    latest_payment,
    link_order_flow,
    paid_update,
    paysupport_flow,
    paysupport_ticket_flow,
    stars_invoice_once_flow,
    stars_order,
    stars_order_flow,
    stars_payment_flow,
    stars_refusals_flow,
    subscriptions,
)


async def test_link_order_on_standalone(standalone_screens):
    await link_order_flow(standalone_screens)


async def test_stars_order_on_standalone(standalone_screens):
    await stars_order_flow(standalone_screens)


async def test_stars_payment_on_standalone(standalone_screens):
    await stars_payment_flow(standalone_screens)


async def test_stars_refusals_on_standalone(standalone_screens):
    await stars_refusals_flow(standalone_screens)


async def test_successful_payment_delivered_twice_at_once_credits_once(standalone_screens):
    """Two webhook deliveries of one `successful_payment` race on Postgres (spec 4.5)."""
    world = await open_world(standalone_screens, Fixture(subscriptions=False))
    try:
        payment = await stars_order(world)
        start = ports(world).clock.now()
        update = paid_update(world, payment.id, payment.amount_stars)
        await asyncio.gather(*(world.app.feed(world.bot, update) for _ in range(3)))
        subs = await subscriptions(world)
        assert [sub.expires_at - start for sub in subs] == [timedelta(days=30)]
        assert (await latest_payment(world)).status == "succeeded"
    finally:
        await world.close()


async def test_paysupport_on_standalone(standalone_screens):
    await paysupport_flow(standalone_screens)


async def test_documents_commands_on_standalone(standalone_screens):
    await documents_commands_flow(standalone_screens)


async def test_stars_invoice_once(standalone_screens):
    await stars_invoice_once_flow(standalone_screens)


async def test_paysupport_ticket_on_standalone(standalone_screens):
    await paysupport_ticket_flow(standalone_screens)
