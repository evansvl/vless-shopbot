"""Fixtures of the screen parity harness on the memory backend."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from .fixture import MemoryScreens


@pytest.fixture
def memory_screens() -> Iterator[MemoryScreens]:
    backend = MemoryScreens()
    try:
        yield backend
    finally:
        backend.close()
