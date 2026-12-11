"""Screen deviations of a run in the terminal summary, with or without xdist (tests/conftest.py).

`core.screens.compare.check` notes each deviation from tests/snapshots it applies. The report of
the test carries the notes to the main process (an xdist worker has no terminal), which prints
them once at the end of the run with `compare.report`.
"""

from __future__ import annotations

import sys

import pytest

KEY = "screen_deviation"
CARRIED: set[str] = set()


def _compare():
    return sys.modules.get("core.screens.compare")


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    outcome = yield
    compare = _compare()
    if compare is not None and compare.APPLIED:
        report = outcome.get_result()
        report.user_properties.extend((KEY, line) for line in sorted(compare.summary_lines()))
        compare.APPLIED.clear()


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    CARRIED.update(value for key, value in report.user_properties if key == KEY)


def pytest_terminal_summary(terminalreporter) -> None:
    if CARRIED:
        from core.screens import compare

        compare.report(terminalreporter, CARRIED)
