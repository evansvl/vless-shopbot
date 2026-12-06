"""The map of tests that row 3.8 removes, moves or renames (design 3.8, decisions L1 and L2).

`retired_tests.ids` is every test id the whole suite collected at `3474804`, the commit before
row 3.8. Every id of that list that is no longer collected must be a key of `retired_tests.toml`.
An entry holds exactly one of:

- `replaced_by`: collected tests that check the same behaviour, plus a `note`. A function id
  without parameters stands for all of its parametrized ids. A moved or renamed test is retired
  with its new id here;
- `reason` and `cite`: the behaviour is gone on purpose, and the decision (plan item, owner
  decision, spec section) that removed it;
- `gap`: the 3.8 commit that adds the replacement, plus a `note`. A gap is allowed only while the
  old test is still collected, and not at all once the old tests are deleted (`DELETION_DONE`).

Ids that are still collected may already have an entry: that is the plan for them.
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IDS = Path(__file__).with_name("retired_tests.ids")
MAP = Path(__file__).with_name("retired_tests.toml")

DELETION_DONE = False
"""Set by the commit that deletes the old tests (design 3.8, commit 6): from then on no `gap`."""

COMMITS = frozenset({"1", "2", "3", "4a", "4b", "5", "6", "7", "8"})
"""Commit labels of design 3.8, section 7, that a `gap` may name."""

KINDS = ("replaced_by", "reason", "gap")


def frozen_ids(path: Path = IDS) -> list[str]:
    """The ids of the suite before row 3.8; `#` lines are comments."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return [line for line in lines if line and not line.startswith("#")]


def load_map(path: Path = MAP) -> dict[str, dict]:
    with path.open("rb") as file:
        return tomllib.load(file)


def _covers(target: str, collected: frozenset[str]) -> bool:
    """`target` is a collected id, or a function id whose parametrized ids are collected."""
    return target in collected or any(item.startswith(target + "[") for item in collected)


def entry_problems(key: str, entry: object, *, deletion_done: bool) -> list[str]:
    """What is wrong with one entry by itself, without looking at the collection."""
    if not isinstance(entry, Mapping):
        return [f"{key}: not a table"]
    kinds = [kind for kind in KINDS if kind in entry]
    if len(kinds) != 1:
        return [f"{key}: needs exactly one of {', '.join(KINDS)}, has {kinds or 'none'}"]
    allowed = {"replaced_by": {"replaced_by", "note"}, "reason": {"reason", "cite", "note"}}
    allowed["gap"] = {"gap", "note"}
    problems = [f"{key}: unknown field {name!r}" for name in set(entry) - allowed[kinds[0]]]
    kind = kinds[0]
    if kind == "replaced_by":
        targets = entry["replaced_by"]
        if (
            not isinstance(targets, list)
            or not targets
            or not all(isinstance(target, str) and "::" in target for target in targets)
        ):
            problems.append(f"{key}: replaced_by must be a non-empty list of test ids")
        else:
            for target in targets:
                if not (ROOT / target.split("::", 1)[0]).is_file():
                    problems.append(f"{key}: replaced_by names a missing file: {target}")
        if not str(entry.get("note", "")).strip():
            problems.append(f"{key}: replaced_by needs a note")
    elif kind == "reason":
        if not str(entry["reason"]).strip() or not str(entry.get("cite", "")).strip():
            problems.append(f"{key}: a reason needs a cite of the decision")
    else:
        if entry["gap"] not in COMMITS:
            problems.append(f"{key}: gap must name a commit of design 3.8: {entry['gap']!r}")
        if not str(entry.get("note", "")).strip():
            problems.append(f"{key}: gap needs a note")
        if deletion_done:
            problems.append(f"{key}: gap left after the old tests were deleted")
    return problems


def map_problems(
    frozen: Iterable[str], table: Mapping[str, object], *, deletion_done: bool = DELETION_DONE
) -> list[str]:
    """Problems that need no collection: unknown keys and malformed entries."""
    known = set(frozen)
    problems = [f"{key}: not an id of retired_tests.ids" for key in table if key not in known]
    for key, entry in table.items():
        problems += entry_problems(key, entry, deletion_done=deletion_done)
    return problems


def collection_problems(
    frozen: Iterable[str], collected: Iterable[str], table: Mapping[str, object]
) -> list[str]:
    """Problems against the whole suite's collection: unmapped retired ids, stale gaps and
    replacements that are not collected or are themselves on the way out."""
    current = frozenset(collected)
    problems = []
    for key in frozen:
        if key in current:
            continue
        entry = table.get(key)
        if entry is None:
            problems.append(f"{key}: no longer collected and not in retired_tests.toml")
        elif isinstance(entry, Mapping) and "gap" in entry:
            problems.append(f"{key}: no longer collected but still a gap ({entry['gap']})")
    for key, entry in table.items():
        if not isinstance(entry, Mapping):
            continue
        for target in entry.get("replaced_by", ()) if isinstance(entry, Mapping) else ():
            if not isinstance(target, str):
                continue
            if not _covers(target, current):
                problems.append(f"{key}: replaced_by is not collected: {target}")
            elif target in table or any(
                other.startswith(target + "[") for other in table if other in current
            ):
                problems.append(f"{key}: replaced_by is itself retired: {target}")
    return problems
