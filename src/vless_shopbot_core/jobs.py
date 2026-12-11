"""The core's side of `Jobs`: what a due job does (plan 3.2 `Jobs`, spec 4.5).

The implementation of `Jobs` keeps the jobs and calls `run_job` when one is due: standalone from
the bot's background loop (`StandaloneShop.run_due_jobs`), hosted from its queue worker.

- `stars_scan` with a `fact`: a `successful_payment` the port refused. Telegram already took the
  stars, so the fact is recorded again by `Payments.settle` (idempotent by payment and charge).
- `stars_refund` with a `fact`: a `refunded_payment` the port refused, marked again by
  `Payments.mark_refunded`.
- `payment_check`: asks the provider through `MerchantGateway.request_check`.
- `stars_scan` without a fact (scheduled before ok to `pre_checkout_query`, with the payer):
  a recorded payment finishes it; a pending one is checked again until its invoice ends; one
  that ended with no `successful_payment` recorded, after Telegram got ok, is
  `UnconfirmedStarsPayment` with an owner alert. The reconciliation by `getStarTransactions`
  that would find the charge itself is not in the core yet.
- A stars job without what it needs (`stars_refund` without a fact, `stars_scan` without a
  payer) is `UnconfirmedStarsPayment` with an owner alert, never a silent done.

A refusal (`DomainError`) or any other error of a kept fact becomes `TemporaryFailure`: the job stays and is retried
with a delay; the implementation gives up after its limit and puts it in the operations queue.
"""

from __future__ import annotations

import logging

from .errors import DomainError, TemporaryFailure
from .models import JobRequest, OwnerEvent, ShopScope
from .ports import Backends

__all__ = ["UnconfirmedStarsPayment", "run_job", "unconfirmed_key"]

log = logging.getLogger(__name__)


async def run_job(backends: Backends, s: ShopScope, job: JobRequest) -> None:
    """Runs one due job; raises `TemporaryFailure` when it must be retried later."""
    if job.kind == "payment_check":
        await backends.merchant.request_check(s, job.payment_id)
        return
    if job.fact is None:
        await _scan(backends, s, job)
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


class UnconfirmedStarsPayment(RuntimeError):
    """A stars job that cannot end well: the owner is alerted; standalone queues the job."""


_NO_PAYER = "Нет плательщика у проверки оплаты звёздами"
_NO_FACT = "Нет данных о возврате звёзд"
_UNPAID = "Telegram получил ok, но оплата звёздами не записана"
_RECORDED = frozenset({"succeeded", "refunded", "charged_back"})


async def _scan(backends: Backends, s: ShopScope, job: JobRequest) -> None:
    """`stars_scan` after ok to `pre_checkout_query`: was the payment recorded in time?"""
    if job.kind != "stars_scan":
        await _give_up(backends, s, job, _NO_FACT)
    if job.payer is None:
        await _give_up(backends, s, job, _NO_PAYER)
    payment = await backends.payments.for_payer(s, job.payment_id, job.payer)
    # Only a recorded charge ends the scan: spec 4.5 lets a charge land on a cancelled payment.
    if payment is not None and payment.status in _RECORDED:
        log.info("operation=core_job kind=stars_scan result=%s", payment.status)
        return
    ends = payment.expires_at if payment is not None else None
    if ends is not None and backends.clock.now() < ends:
        raise TemporaryFailure("the stars invoice is still open")
    await _give_up(backends, s, job, _UNPAID)


def unconfirmed_key(bot_id: str, kind: str, payment_id: str) -> str:
    """The outbox `request_key` of the owner's message when a stars job of `kind` gives up.

    One message per bot, job kind and payment; standalone looks it up by this exact key to
    know that the owner was told about this very job (row 3.7).
    """
    return f"stars:{bot_id}:{kind}:unconfirmed:{payment_id}"


async def _give_up(backends: Backends, s: ShopScope, job: JobRequest, what: str) -> None:
    """Alerts the owner once per job kind and payment, then fails the job."""
    event = OwnerEvent(
        kind="operations_attention",
        subject_id=f"payment:{job.payment_id}",
        details=(
            ("Что случилось", what),
            ("Платёж", job.payment_id),
            ("Плательщик", str(job.payer) if job.payer is not None else ""),
            ("Что сделать", "Проверьте платёж в Telegram и в карточке пользователя."),
        ),
    )
    key = unconfirmed_key(s.bot_id, job.kind, job.payment_id)
    try:
        await backends.outbox.to_owner(s, event, key)
    except Exception as failure:
        log.error("operation=core_job_alert result=failed error_type=%s", type(failure).__name__)
    log.error("operation=core_job kind=%s result=unconfirmed payment=%s", job.kind, job.payment_id)
    raise UnconfirmedStarsPayment(what)
