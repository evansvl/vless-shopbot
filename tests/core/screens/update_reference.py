"""Rewrites the reference snapshot of scenarios from the core app: the only way to change it.

    .venv/bin/python tests/core/screens/update_reference.py <scenario> [<scenario> ...]

The scenarios run on the memory backend with the real screens; the command prints the diff
against the current reference and writes tests/snapshots/<scenario>.json. It refuses:

- while tests/test_screen_snapshots.py exists: the old `BotApplication` still has to match the
  same files, so until row 3.8 removes it a changed screen is declared in deviations.toml;
- a pending scenario, and a run without scenario names (there is no "update everything").

`SNAPSHOT_UPDATE=1` is ignored by the core screen tests; it only rewrites the old app's files.
After an update, delete the scenario's entries in deviations.toml: the test reports them as
stale. Commit the snapshot with the screen change and explain it in the report (plan 10.14).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.screens.compare import SNAPSHOTS, compare, dump, load_deviations  # noqa: E402
from core.screens.fixture import MemoryScreens  # noqa: E402
from core.screens.runner import run_scenario  # noqa: E402
from core.screens.scenarios import SCENARIOS  # noqa: E402

OLD_TEST = Path(__file__).resolve().parents[2] / "test_screen_snapshots.py"


async def _record(name: str) -> dict:
    scenario = SCENARIOS[name]
    backend = MemoryScreens()
    try:
        recording, _ = await run_scenario(
            backend, name, scenario.fixture, scenario.steps, errors=scenario.errors
        )
    finally:
        backend.close()
    return recording


def main(
    argv: Sequence[str] | None = None,
    *,
    snapshots: Path = SNAPSHOTS,
    old_test: Path = OLD_TEST,
    out=None,
) -> int:
    out = out or sys.stdout
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("scenarios", nargs="+", help="scenario names from scenarios.py")
    args = parser.parse_args(argv)
    if old_test.exists():
        print(
            f"refused: {old_test.name} still checks the old app against these files. "
            "Until row 3.8 removes it, declare the change in tests/core/screens/deviations.toml.",
            file=out,
        )
        return 2
    for name in args.scenarios:
        if name not in SCENARIOS:
            print(f"refused: unknown scenario {name!r}", file=out)
            return 2
        if SCENARIOS[name].pending:
            print(f"refused: {name} is pending ({', '.join(SCENARIOS[name].missing)})", file=out)
            return 2
    deviations = load_deviations()
    for name in args.scenarios:
        recording = asyncio.run(_record(name))
        path = snapshots / f"{name}.json"
        if path.exists():
            expected = json.loads(path.read_text(encoding="utf-8"))
            outcome = compare(name, recording, backend="memory", expected=expected, deviations=[])
            print(outcome.diff or f"{name}: no visible change", file=out)
        path.write_text(dump(recording), encoding="utf-8", newline="\n")
        print(f"written {path}", file=out)
        stale = [d for d in deviations if d.scenario == name]
        if stale:
            print(f"delete the {len(stale)} [[{name}]] entries in deviations.toml", file=out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
