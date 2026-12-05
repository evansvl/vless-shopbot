"""Compares a recording of the core app with the stage 0 reference in tests/snapshots.

Both sides are normalised first, removing only what legitimately differs between the old
`BotApplication` and the core `ShopApp`:

- callback data of a button: the old app's `<action> <token N>` with its `data`, the core's
  `m:<token>` or `a:<action>:<id>`. Only that the button is a callback button is compared;
  action names, tokens, ids and random idempotency keys are internal;
- `get_me` requests: how the bot learns its username is not visible to the user.

Everything else is compared exactly: the order of requests, `send` versus `edit`, `parse_mode`,
texts and captions, callback answers, button labels, rows and their order, URLs, `copy_text`,
`web_app`, styles and custom emoji.

A difference is allowed only by a deviation in deviations.toml (README.md). A deviation that
matches nothing fails the comparison too, so the list never outlives its reason.
"""

from __future__ import annotations

import difflib
import json
import re
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SNAPSHOTS = Path(__file__).resolve().parents[2] / "snapshots"
DEVIATIONS = Path(__file__).with_name("deviations.toml")
CALLBACK = "<callback>"
MISSING = "<missing>"
PAYMENT = "<payment>"
"""In a pinned `now`: the payment id, `pay-N` on memory and a uuid on standalone. Everything
around it is compared exactly, and every `<payment>` of one value is the same id."""
_PATH = re.compile(r"steps\[\d+\](\.[a-z_]+|\[\d+\])*")
_FIELDS = {"path", "row", "reason", "now", "backend"}
BACKENDS = {"memory", "standalone"}


@dataclass(frozen=True, eq=False)
class Deviation:
    """An intentional difference from the reference, declared by a screen row."""

    scenario: str
    path: str
    row: str
    reason: str
    now: Any = None
    """The accepted new value at `path` (normalised, `PAYMENT` for the payment id); None
    accepts any value there."""
    backend: str | None = None
    """Only on this backend (`memory` or `standalone`); None on every backend."""

    def covers(self, path: str) -> bool:
        return path == self.path or path.startswith((self.path + ".", self.path + "["))

    def describe(self) -> str:
        where = f" [{self.backend}]" if self.backend else ""
        return f"{self.scenario}{where} {self.path} (row {self.row}): {self.reason}"


@dataclass(frozen=True)
class Difference:
    path: str
    expected: Any
    actual: Any

    def describe(self) -> str:
        return (
            f"{self.path}\n    reference: {json.dumps(self.expected, ensure_ascii=False)}"
            f"\n    core:      {json.dumps(self.actual, ensure_ascii=False)}"
        )


@dataclass
class Outcome:
    problems: list[str]
    applied: list[Deviation]
    diff: str

    @property
    def ok(self) -> bool:
        return not self.problems


def load_deviations(path: Path = DEVIATIONS) -> list[Deviation]:
    """Deviations of every scenario: `[[<scenario>]]` tables with path, row and reason."""
    raw = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    result = []
    for scenario, entries in raw.items():
        if not isinstance(entries, list):
            raise ValueError(f"{path.name}: use [[{scenario}]] (an array of tables)")
        for entry in entries:
            unknown = set(entry) - _FIELDS
            if unknown:
                raise ValueError(f"{path.name} [[{scenario}]]: unknown keys {sorted(unknown)}")
            for key in ("path", "row", "reason"):
                if not str(entry.get(key, "")).strip():
                    raise ValueError(f"{path.name} [[{scenario}]]: `{key}` is required")
            if not _PATH.fullmatch(entry["path"]):
                raise ValueError(f"{path.name} [[{scenario}]]: bad path {entry['path']!r}")
            if entry.get("backend") not in (None, *BACKENDS):
                raise ValueError(f"{path.name} [[{scenario}]]: backend is memory or standalone")
            result.append(Deviation(scenario=scenario, **entry))
    return result


def reference(name: str) -> dict:
    """The stage 0 snapshot of a scenario; never written by this harness."""
    return json.loads((SNAPSHOTS / f"{name}.json").read_text(encoding="utf-8"))


def _cell(cell: dict) -> dict:
    out = {key: value for key, value in cell.items() if key != "data"}
    if "callback" in out:
        out["callback"] = CALLBACK
    return out


def _call(call: dict) -> dict:
    out = dict(call)
    if out.get("keyboard") is not None:
        out["keyboard"] = [[_cell(cell) for cell in row] for row in out["keyboard"]]
    return out


def normalise(recording: dict) -> dict:
    """The recording without what legitimately differs between the two apps."""
    return {
        "scenario": recording["scenario"],
        "steps": [
            {
                "step": step["step"],
                "calls": [_call(c) for c in step["calls"] if c.get("method") != "get_me"],
            }
            for step in recording["steps"]
        ],
    }


def differences(expected: Any, actual: Any, path: str = "") -> list[Difference]:
    """Leaf differences with paths like `steps[0].calls[1].keyboard[0][1].text`."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        found = []
        for key in [*expected, *(k for k in actual if k not in expected)]:
            sub = f"{path}.{key}" if path else key
            found += differences(expected.get(key, MISSING), actual.get(key, MISSING), sub)
        return found
    if isinstance(expected, list) and isinstance(actual, list):
        found = []
        for index in range(max(len(expected), len(actual))):
            left = expected[index] if index < len(expected) else MISSING
            right = actual[index] if index < len(actual) else MISSING
            found += differences(left, right, f"{path}[{index}]")
        return found
    return [] if expected == actual else [Difference(path, expected, actual)]


def _at(value: Any, path: str) -> Any:
    for part in re.findall(r"\.?([a-z_]+)|\[(\d+)\]", path):
        key, index = part
        try:
            value = value[key] if key else value[int(index)]
        except (KeyError, IndexError, TypeError):
            return MISSING
    return value


def pinned(now: Any, value: Any) -> bool:
    """`value` is `now`, with each `PAYMENT` standing for one and the same payment id."""
    if now == value:
        return True
    wanted = json.dumps(now, ensure_ascii=False, sort_keys=True)
    got = json.dumps(value, ensure_ascii=False, sort_keys=True)
    if PAYMENT not in wanted:
        return False
    first, *rest = (re.escape(part) for part in wanted.split(PAYMENT))
    pattern = first + "".join(
        ("(?P<id>[A-Za-z0-9-]+)" if index == 0 else "(?P=id)") + part
        for index, part in enumerate(rest)
    )
    return re.fullmatch(pattern, got) is not None


def compare(
    name: str,
    actual: dict,
    *,
    backend: str,
    expected: dict | None = None,
    deviations: list[Deviation] | None = None,
) -> Outcome:
    """Checks the recording against the reference, allowing only the declared deviations."""
    want = normalise(reference(name) if expected is None else expected)
    got = normalise(actual)
    mine = [
        d
        for d in (load_deviations() if deviations is None else deviations)
        if d.scenario == name and d.backend in (None, backend)
    ]
    problems, used = [], set()
    for difference in differences(want, got):
        covering = [d for d in mine if d.covers(difference.path)]
        if not covering:
            problems.append("undeclared difference at " + difference.describe())
        used.update(covering)
    for deviation in mine:
        if deviation not in used:
            problems.append(f"stale deviation, nothing differs there: {deviation.describe()}")
            continue
        if deviation.now is not None and not pinned(deviation.now, _at(got, deviation.path)):
            problems.append(
                f"deviation pins another value: {deviation.describe()}\n    core: "
                + json.dumps(_at(got, deviation.path), ensure_ascii=False)
            )
    text = difflib.unified_diff(
        dump(want).splitlines(keepends=True),
        dump(got).splitlines(keepends=True),
        f"snapshots/{name}.json (reference, normalised)",
        f"{name} on {backend} (core, normalised)",
    )
    applied = [d for d in mine if d in used]
    return Outcome(problems, applied, "".join(text))


def dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


APPLIED: list[tuple[str, Deviation]] = []
"""Deviations applied in this process and not reported yet. tests/screen_report.py moves them to
the report of the test, so the main process prints them even when xdist workers applied them."""


def check(name: str, actual: dict, *, backend: str) -> None:
    """Fails the test unless the recording matches the reference up to declared deviations."""
    outcome = compare(name, actual, backend=backend)
    APPLIED.extend((backend, d) for d in outcome.applied)
    if not outcome.ok:
        raise AssertionError(
            f"screens of scenario {name} on {backend} differ from tests/snapshots/{name}.json.\n"
            "Fix the screen, or declare the change in tests/core/screens/deviations.toml "
            "(see tests/core/screens/README.md).\n\n"
            + "\n".join(outcome.problems)
            + "\n\n"
            + outcome.diff
        )


def summary_lines() -> set[str]:
    """Terminal summary lines of `APPLIED`."""
    return {f"{backend}: {deviation.describe()}" for backend, deviation in APPLIED}


def report(terminalreporter: Any, carried: Iterable[str] = ()) -> None:
    """Terminal summary of the deviations applied in this run (tests/screen_report.py).

    `carried` are summary lines that came with the reports of the tests.
    """
    lines = summary_lines() | set(carried)
    if not lines:
        return
    terminalreporter.section("screen deviations from tests/snapshots (deviations.toml)")
    for line in sorted(lines):
        terminalreporter.write_line(line)
    APPLIED.clear()
