"""Row 3.10 flows of tests/core/screens/test_balance.py on standalone Postgres."""

from __future__ import annotations

from core.screens.test_balance import (
    balance_section_flow,
    history_pages_flow,
    topup_below_minimum_flow,
    topup_link_flow,
    topup_stars_flow,
)


async def test_balance_section_on_standalone(standalone_screens):
    await balance_section_flow(standalone_screens)


async def test_history_pages_on_standalone(standalone_screens):
    await history_pages_flow(standalone_screens)


async def test_topup_by_link_on_standalone(standalone_screens):
    await topup_link_flow(standalone_screens)


async def test_topup_by_stars_on_standalone(standalone_screens):
    await topup_stars_flow(standalone_screens)


async def test_topup_below_minimum_on_standalone(standalone_screens):
    await topup_below_minimum_flow(standalone_screens)
