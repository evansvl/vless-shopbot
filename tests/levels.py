"""Test levels and markers: which tests a run selects (imported by tests/conftest.py).

Markers (registered in pyproject.toml):

- postgres: needs a real PostgreSQL server; set from the fixtures that open one;
- slow: starts real Python processes (process death, import checks); marked in the test files;
- snapshot: screen snapshots and their harness (`tests/core/screens`, `tests/standalone/screens`,
  `tests/test_screen_snapshots.py`);
- money: money rules checked with many generated examples (`tests/core/test_money_*.py`,
  `tests/test_device_terms.py`);
- mutation: deliberately broken fakes a contract must catch.

Levels (`--level`; commands in the Makefile and the README):

- fast: the default of a bare `pytest`. Unit tests on SQLite and memory fakes: no postgres, slow,
  snapshot or mutation tests. Postgres URLs are removed from the environment, so tests that can
  run on either database run on SQLite.
- commit: fast, plus every test of the files that depend on what changed since
  `--changed-since` (all markers, Postgres included). Contract tests of those files are kept
  only for the contract areas the change names (`dependents.py`).
- full: every test.
- money: the money and mutation tests.

Hypothesis profiles: `dev` (20 examples) for fast and commit, `full` (100 examples, the Hypothesis
default the suite had before the levels) for full and for `pytest <paths>`, `money` (500) for
money. Tests that asked for more examples than the default ask for a multiple of the profile's
count. `HYPOTHESIS_PROFILE=<name>` chooses a profile for any level.

`pytest <paths>` without `--level` runs every test in those paths, as before the levels.
"""

from __future__ import annotations

import os
import re
from datetime import timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LEVELS = ("fast", "commit", "full", "money")
POSTGRES_ENV = ("SHOPBOT_TEST_PG_BASE_URL", "SHOPBOT_TEST_POSTGRES_URL")
POSTGRES_FIXTURES = frozenset({"standalone_postgres", "postgres", "restored", "migrated_template"})
"""Fixtures that open a real PostgreSQL server (each skips without its URL)."""
SNAPSHOT_PATHS = (
    "tests/core/screens/",
    "tests/standalone/screens/",
    "tests/test_screen_snapshots.py",
)
MONEY_PATHS = ("tests/core/test_money_", "tests/test_device_terms.py")
MUTATION_PATHS = ("tests/core/test_contracts_money_mutants.py",)
HYPOTHESIS_PROFILES = {"fast": "dev", "commit": "dev", "full": "full", "money": "money"}
COLLECTED = pytest.StashKey[tuple[str, ...]]()
"""Node ids of every collected test, before the level and `-k` select (tests/retired.py)."""
WHOLE_SUITE = pytest.StashKey[bool]()
"""Whether this run collected the whole suite: no paths but `tests/`, no `--lf` or `--ignore`."""
NOT_FAST = ("postgres", "slow", "snapshot", "mutation")
CONTRACT_ID = re.compile(r"\[(?:[^\]]*-)?([A-Z][A-Za-z]+)\.[a-z_0-9]+\]$")
"""Contract area in a parametrized contract test id: `test_contract[Balance.rule]`."""


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("levels", "test levels (tests/levels.py)")
    group.addoption(
        "--level",
        choices=LEVELS,
        default=None,
        help="fast (default without paths), commit, full (default with paths) or money",
    )
    group.addoption(
        "--changed-since",
        default="HEAD",
        metavar="REF",
        help="commit level: git revision the change is compared with (default HEAD: uncommitted)",
    )


def pytest_configure(config: pytest.Config) -> None:
    worker = getattr(config, "workerinput", None)
    if worker is not None:
        # An xdist worker gets the paths as explicit arguments: it takes the main process's level.
        config.option.level = worker["level"]
        config.stash[WHOLE_SUITE] = worker.get("whole_suite", False)
    else:
        config.stash[WHOLE_SUITE] = _whole_suite(config)
    if worker is None and config.option.level is None:
        explicit = config.args_source == pytest.Config.ArgsSource.ARGS
        config.option.level = "full" if explicit else "fast"
    if config.option.level == "fast":
        for name in POSTGRES_ENV:
            os.environ.pop(name, None)
    _hypothesis_profile(config)


def _whole_suite(config: pytest.Config) -> bool:
    """No narrowing of what is collected: only `tests/` (or the root) as paths, no last-failed,
    stepwise, ignore or deselect options. `-k` and the level select after collection."""
    narrowing = ("lf", "failedfirst", "stepwise", "ignore", "ignore_glob", "deselect")
    if any(getattr(config.option, name, None) for name in narrowing):
        return False
    if config.args_source != pytest.Config.ArgsSource.ARGS:
        return True
    here = config.invocation_params.dir
    whole = {(ROOT / "tests").resolve(), ROOT.resolve()}
    return all("::" not in arg and (here / arg).resolve() in whole for arg in config.args)


def _hypothesis_profile(config: pytest.Config) -> None:
    """Loads the profile of the level before the test modules read it at import time."""
    from hypothesis import settings

    # A deadline of a second, not 200 ms: one example must not fail because xdist keeps every
    # core busy. The money profile runs long and has none.
    settings.register_profile("dev", max_examples=20, deadline=timedelta(seconds=1))
    settings.register_profile(
        "full", max_examples=100, deadline=timedelta(seconds=1), print_blob=True
    )
    settings.register_profile("money", max_examples=500, deadline=None, print_blob=True)
    if config.getoption("hypothesis_profile", None) is not None:
        return
    name = os.environ.get("HYPOTHESIS_PROFILE") or HYPOTHESIS_PROFILES[config.option.level]
    if name == "full" and os.environ.get("CI"):
        # On a CI server Hypothesis loads its own `ci` profile (100 examples, derandomized, no
        # deadline, no example database): CI keeps it, as before the levels.
        name = "ci"
    settings.load_profile(name)


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node) -> None:
    """xdist: every worker runs at the level of the main process."""
    node.workerinput["level"] = node.config.option.level
    node.workerinput["whole_suite"] = node.config.stash[WHOLE_SUITE]


def _path(item: pytest.Item) -> str:
    return Path(item.path).resolve().relative_to(ROOT).as_posix()


def mark(item: pytest.Item) -> None:
    """Adds the markers that follow from the test's path and fixtures."""
    path = _path(item)
    if POSTGRES_FIXTURES.intersection(getattr(item, "fixturenames", ())):
        item.add_marker(pytest.mark.postgres)
    if path.startswith(SNAPSHOT_PATHS):
        item.add_marker(pytest.mark.snapshot)
    if path.startswith(MONEY_PATHS):
        item.add_marker(pytest.mark.money)
    if path.startswith(MUTATION_PATHS):
        item.add_marker(pytest.mark.mutation)


def _fast(item: pytest.Item) -> bool:
    return not any(item.get_closest_marker(name) for name in NOT_FAST)


def _selected(config: pytest.Config, items: list[pytest.Item]) -> list[pytest.Item]:
    level = config.option.level
    if level == "full":
        return items
    if level == "fast":
        return [item for item in items if _fast(item)]
    if level == "money":
        return [
            item
            for item in items
            if item.get_closest_marker("money") or item.get_closest_marker("mutation")
        ]
    from dependents import changed_files, contract_areas, dependent_tests

    changed = changed_files(ROOT, config.option.changed_since)
    files = dependent_tests(ROOT, changed)
    areas = contract_areas(changed)

    def touched(item: pytest.Item) -> bool:
        if files is not None and _path(item) not in files:
            return False
        area = CONTRACT_ID.search(item.name)
        return area is None or areas is None or area.group(1) in areas

    return [item for item in items if _fast(item) or touched(item)]


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    config.stash[COLLECTED] = tuple(item.nodeid for item in items)
    for item in items:
        mark(item)
    selected = _selected(config, items)
    if len(selected) != len(items):
        kept = {id(item) for item in selected}
        config.hook.pytest_deselected(items=[item for item in items if id(item) not in kept])
        items[:] = selected
