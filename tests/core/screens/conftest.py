"""Fixtures of the screen parity harness on the memory backend."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from .compare import report
from .fixture import MemoryScreens


@pytest.fixture
def memory_screens() -> Iterator[MemoryScreens]:
    backend = MemoryScreens()
    try:
        yield backend
    finally:
        backend.close()


def pytest_terminal_summary(terminalreporter) -> None:
    report(terminalreporter)
