"""Row 3.6 flows of tests/core/screens/test_info_promo.py on standalone Postgres."""

from __future__ import annotations

from core.screens.test_info_promo import (
    bad_codes_keep_the_bot_waiting_flow,
    free_days_create_then_extend_a_subscription_flow,
)


async def test_free_days_create_then_extend_a_subscription_on_standalone(standalone_screens):
    await free_days_create_then_extend_a_subscription_flow(standalone_screens)


async def test_bad_codes_keep_the_bot_waiting_on_standalone(standalone_screens):
    await bad_codes_keep_the_bot_waiting_flow(standalone_screens)
