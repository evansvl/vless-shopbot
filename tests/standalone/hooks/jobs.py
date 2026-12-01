"""Harness hooks of jobs and the operations queue (row 2.4; the queue is row О)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from vless_shopbot_core.models import JobRequest
from vless_shopbot_core.operations import OperationRecord, OperationsQueue

from . import pending

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "jobs", "2.4"


async def seed(shop: Shop) -> None:
    """Nothing to seed by default."""


async def jobs(shop: Shop) -> list[JobRequest]:
    """Jobs that `Jobs.schedule` queued and that have not run."""
    raise pending(AREA, ROW, "jobs")


def operations(shop: Shop) -> OperationsQueue | None:
    """The operations queue of the shop; None while there is none (contracts skip)."""
    return None


async def add_operation(shop: Shop, record: OperationRecord) -> None:
    """A record in the operations queue of the shop."""
    raise pending(AREA, ROW, "add_operation")
