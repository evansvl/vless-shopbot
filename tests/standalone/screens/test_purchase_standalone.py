"""Row 3.4 flows of tests/core/screens/test_purchase.py on standalone Postgres."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from core.screens.test_purchase import (
    extra_devices_flow,
    purchase_with_extra_devices_flow,
    renewal_with_fewer_devices_flow,
    upgrade_and_downgrade_flow,
)


@pytest.fixture
def shop(standalone_screens):
    """The screens' shop with its clock moved to the current second.

    `Payments.open` creates the engine order on the system clock, while the screens' clock is
    the snapshot moment `NOW`, now in the past: every quote would be stale. These flows compare
    no snapshots, so they run at the current time, as production does.
    """
    clock = standalone_screens.harness.clock
    clock.advance(max(datetime.now(UTC).replace(microsecond=0) - clock.now(), timedelta(0)))
    return standalone_screens


async def test_purchase_with_extra_devices_on_standalone(shop):
    await purchase_with_extra_devices_flow(shop)


async def test_renewal_with_fewer_devices_on_standalone(shop):
    await renewal_with_fewer_devices_flow(shop)


async def test_upgrade_and_downgrade_on_standalone(shop):
    await upgrade_and_downgrade_flow(shop)


async def test_extra_devices_on_standalone(shop):
    await extra_devices_flow(shop)
