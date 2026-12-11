"""Every snapshot scenario on the core app with the memory backend (plan 10.14).

A scenario is skipped while the screen modules of its rows are missing (`scenarios.py`).
"""

from __future__ import annotations

import pytest

from .compare import check
from .runner import run_scenario
from .scenarios import SCENARIOS


@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_screens_match_snapshot_on_memory(name, memory_screens):
    scenario = SCENARIOS[name]
    if scenario.pending:
        pytest.skip(f"pending: rows {', '.join(scenario.rows)} ({', '.join(scenario.missing)})")
    recording, _ = await run_scenario(
        memory_screens, name, scenario.fixture, scenario.steps, errors=scenario.errors
    )
    check(name, recording, backend="memory")
