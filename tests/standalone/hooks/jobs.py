"""Harness hooks of jobs and the operations queue (row 2.4; the queue is row О).

The queue the contracts see is `StoredOperationsQueue`: records the standalone ports write
themselves, such as a dispute after a won dispute (`jobs.record_manual_review`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from shop_bot.standalone.jobs import (
    JOB_KINDS,
    RUNNING,
    SCHEDULED,
    job_request,
    put_operation,
)
from shop_bot.standalone.jobs import operations as stored_operations
from vless_shopbot_core.models import JobRequest
from vless_shopbot_core.operations import OperationRecord, OperationsQueue
from vless_shopbot_infrastructure.db import Job

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "jobs", "2.4"


async def seed(shop: Shop) -> None:
    """Nothing to seed by default."""


async def jobs(shop: Shop) -> list[JobRequest]:
    """Jobs that `Jobs.schedule` queued and that have not run."""

    def read() -> list[JobRequest]:
        with shop.ctx.transaction() as session:
            rows = session.scalars(
                select(Job)
                .where(Job.kind.in_(JOB_KINDS), Job.state.in_([SCHEDULED, RUNNING]))
                .order_by(Job.available_at, Job.id)
            ).all()
            return [job_request(row) for row in rows]

    return await shop.ctx.run(read)


def operations(shop: Shop) -> OperationsQueue | None:
    """The operations queue of the shop."""
    return stored_operations(shop.ctx)


async def add_operation(shop: Shop, record: OperationRecord) -> None:
    """A record in the operations queue of the shop, with the token the contract chose."""

    def write() -> None:
        with shop.ctx.transaction() as session:
            put_operation(session, record)

    await shop.ctx.run(write)
