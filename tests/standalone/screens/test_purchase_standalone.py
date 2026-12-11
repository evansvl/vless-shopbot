"""Row 3.4 flows of tests/core/screens/test_purchase.py on standalone Postgres."""

from __future__ import annotations

from core.screens.test_purchase import (
    extra_devices_flow,
    purchase_with_extra_devices_flow,
    renewal_with_fewer_devices_flow,
    upgrade_and_downgrade_flow,
)


async def test_purchase_with_extra_devices_on_standalone(standalone_screens):
    await purchase_with_extra_devices_flow(standalone_screens)


async def test_renewal_with_fewer_devices_on_standalone(standalone_screens):
    await renewal_with_fewer_devices_flow(standalone_screens)


async def test_upgrade_and_downgrade_on_standalone(standalone_screens):
    await upgrade_and_downgrade_flow(standalone_screens)


async def test_extra_devices_on_standalone(standalone_screens):
    await extra_devices_flow(standalone_screens)
