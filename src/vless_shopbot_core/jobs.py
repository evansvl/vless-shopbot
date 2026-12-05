"""The core's side of `Jobs`: what a due job does (plan 3.2 `Jobs`, spec 4.5).

The implementation of `Jobs` keeps the jobs and calls `run_job` when one is due: standalone from
the bot's background loop (`StandaloneShop.run_due_jobs`), hosted from its queue worker.

- `stars_scan` with a `fact`: a `successful_payment` the port refused. Telegram already took the
  stars, so the fact is recorded again by `Payments.settle` (idempotent by payment and charge).
- `stars_refund` with a `fact`: a `refunded_payment` the port refused, marked again by
  `Payments.mark_refunded`.
- `payment_check`: asks the provider through `MerchantGateway.request_check`.
- `stars_scan` without a fact (scheduled before ok to `pre_checkout_query`): the reconciliation
  by `getStarTransactions` is not in the core yet; such a job finishes without changes.

A refusal (`DomainError`) or any other error of a kept fact becomes `TemporaryFailure`: the job stays and is retried
with a delay; the implementation gives up after its limit and puts it in the operations queue.
"""

from __future__ import annotations

import logging

from .errors import DomainError, TemporaryFailure
from .models import JobRequest, ShopScope
from .ports import Backends

__all__ = ["run_job"]

log = logging.getLogger(__name__)


async def run_job(backends: Backends, s: ShopScope, job: JobRequest) -> None:
    """Runs one due job; raises `TemporaryFailure` when it must be retried later."""
    if job.kind == "payment_check":
        await backends.merchant.request_check(s, job.payment_id)
        return
    if job.fact is None:
        log.info("operation=core_job kind=%s result=skipped reason=no_fact", job.kind)
        return
    try:
        if job.kind == "stars_refund":
            await backends.payments.mark_refunded(s, job.payment_id, job.fact.tg_charge_id or "")
        else:
            await backends.payments.settle(s, job.payment_id, job.fact)
    except TemporaryFailure:
        raise
    except Exception as error:
        # A refusal or a bug: the fact is the only record of the charge, so it is retried,
        # and the implementation queues it for the owner when it gives up.
        reason = error.code if isinstance(error, DomainError) else type(error).__name__
        log.warning("operation=core_job kind=%s result=refused reason=%s", job.kind, reason)
        raise TemporaryFailure(f"{job.kind} refused: {reason}") from error
    log.info("operation=core_job kind=%s result=recorded payment=%s", job.kind, job.payment_id)
