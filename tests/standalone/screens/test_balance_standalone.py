"""Row 3.10 flows of tests/core/screens/test_balance.py on standalone Postgres."""

from __future__ import annotations

from core.screens.test_balance import (
    balance_section_flow,
    balance_spent_meanwhile_flow,
    history_pages_flow,
    leftovers_with_balance_off_flow,
    pay_from_balance_flow,
    topup_and_pay_by_stars_flow,
    topup_and_pay_flow,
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


async def test_pay_from_balance_on_standalone(standalone_screens):
    await pay_from_balance_flow(standalone_screens)


async def test_topup_and_pay_on_standalone(standalone_screens):
    await topup_and_pay_flow(standalone_screens)


async def test_topup_and_pay_by_stars_on_standalone(standalone_screens):
    await topup_and_pay_by_stars_flow(standalone_screens)


async def test_balance_spent_meanwhile_on_standalone(standalone_screens):
    await balance_spent_meanwhile_flow(standalone_screens)


async def test_leftovers_with_balance_off_on_standalone(standalone_screens):
    await leftovers_with_balance_off_flow(standalone_screens)
