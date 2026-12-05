"""Row 3.5 flows of tests/core/screens/test_payments.py on standalone Postgres."""

from __future__ import annotations

from core.screens.test_payments import link_order_flow, stars_order_flow


async def test_link_order_on_standalone(standalone_screens):
    await link_order_flow(standalone_screens)


async def test_stars_order_on_standalone(standalone_screens):
    await stars_order_flow(standalone_screens)
