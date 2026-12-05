"""Every snapshot scenario on the core app with the standalone backend (plan 10.14).

The same registry, comparator and deviations as tests/core/screens/test_screens.py.
"""

from __future__ import annotations

import pytest
from core.screens import dummy
from core.screens.compare import check, compare
from core.screens.fixture import Fixture, verify_seed
from core.screens.runner import open_world, run_scenario
from core.screens.scenarios import SCENARIOS


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_screens_match_snapshot_on_standalone(name, standalone_screens):
    scenario = SCENARIOS[name]
    if scenario.pending:
        pytest.skip(f"pending: rows {', '.join(scenario.rows)} ({', '.join(scenario.missing)})")
    recording, _ = await run_scenario(
        standalone_screens, name, scenario.fixture, scenario.steps, errors=scenario.errors
    )
    check(name, recording, backend="standalone")


async def test_example_matches_its_snapshot_on_standalone(standalone_screens):
    """The stand-in menu of `core.screens.dummy` on Postgres: runner, seeding and comparator."""
    recording, _ = await run_scenario(
        standalone_screens,
        "main_menu_trial",
        Fixture(trial=True),
        (("send", "/start"),),
        screens=[dummy.register],
    )
    # The real menu of row 3.2 declares deviations for this scenario; the stand-in has none.
    outcome = compare("main_menu_trial", recording, backend="standalone", deviations=[])
    assert outcome.ok, outcome.problems


async def test_seeded_shop_has_the_snapshot_data_on_standalone(standalone_screens):
    world = await open_world(standalone_screens, Fixture(trial=True))
    try:
        await verify_seed(world.harness.backends(world.scope), world.seeded)
    finally:
        await world.close()
    # Before shop_0028 the engine kept one subscription per customer: the second one is a gap,
    # reported rather than dropped silently.
    assert all("uq_subscription_account" in gap for gap in world.seeded.gaps), world.seeded.gaps
    assert len(world.seeded.subscription_ids) + len(world.seeded.gaps) == 2
