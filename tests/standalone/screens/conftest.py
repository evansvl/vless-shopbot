"""Fixtures of the screen parity harness on standalone Postgres.

Skipped without `SHOPBOT_TEST_PG_BASE_URL` (tests/standalone/conftest.py).
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from core.screens.compare import report

from ..databases import Postgres
from .backend import StandaloneScreens


@pytest.fixture
def standalone_screens(standalone_postgres: Postgres) -> Iterator[StandaloneScreens]:
    backend = StandaloneScreens(standalone_postgres)
    try:
        yield backend
    finally:
        backend.close()


def pytest_terminal_summary(terminalreporter) -> None:
    report(terminalreporter)
