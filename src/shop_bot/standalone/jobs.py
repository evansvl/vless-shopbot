"""Standalone `Jobs` and the stored part of the operations queue (plan 3.3 row 2.4, 3.5).

Jobs. `schedule` writes a row of the existing `v5_jobs` table: kind `payment_check`,
`stars_scan` or `stars_refund`, a key derived from (kind, payment, run_at), so the same request
twice is one job. A job with a kept stars fact (`JobRequest.fact`, a `successful_payment` or
`refunded_payment` the port refused) stores the fact and the payer in its payload, and its key is
(kind, payment, Telegram charge): the fact is the only record of the charge, one job per charge.
The row uses its own states (`scheduled`, `running`, `done`, `failed`), never `pending`: the
generic fallback of `Commerce.run_jobs` takes every `pending` job of a kind it does not know and
defers it. `StandaloneJobs.run_due` is the worker loop for these jobs, called by the core bot's
background loop (`compose.StandaloneShop.run_due_jobs`, the `core-jobs` task of the controller,
every `compose.JOBS_INTERVAL` seconds): it claims due rows with a lease, so a worker that dies mid-job leaves the row to be
claimed again, and hands each one to the handler (`vless_shopbot_core.jobs.run_job`). A
`TemporaryFailure` reschedules the job; only after `GIVE_UP_AFTER` past its `run_at`, or on any
other error, the job fails, and the failure becomes a record of the operations queue. A row
whose payload this version cannot read (a `fact` written by another version) fails the same way
when it is claimed, alone: the other jobs of the tick still run.

Operations queue. The legacy queue lists `OperationalMonitor` records (`operations_queue.py`,
row О). Records the standalone ports write themselves have no table there: a dispute after a won
dispute (`money.ManualReview`, kind `payment_event`, state `manual_review`), a failed job
(`job`), a message the outbox gave up on or a paused outbox (`delivery`). They are stored as
`v5_settings` rows `operation-record:<hash>` and served by `StoredOperationsQueue`. The web page
`/operations` uses `CombinedOperationsQueue` (legacy plus stored), and the owner alert of
`OperationalMonitor.notify_owner` counts the stored records through `add_to_alert`. «Решено»
writes the same `v5_audit` journal actions as the legacy queue.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, OperationalError

from vless_shopbot_core.errors import DomainError, NotFound, TemporaryFailure
from vless_shopbot_core.models import JobRequest, PaymentFact, ShopScope
from vless_shopbot_core.operations import (
    KINDS,
    OperationDetail,
    OperationFilter,
    OperationRecord,
    OperationsPage,
    Resolution,
    ResolutionEntry,
    encode_cursor,
    paginate,
)
from vless_shopbot_infrastructure.db import Account, Audit, Job, Setting

from .context import StandaloneContext, SystemClock

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from vless_shopbot_core.money.review import ManualReview
    from vless_shopbot_core.ports import Clock
    from vless_shopbot_infrastructure.db import Database

__all__ = [
    "JOB_KINDS",
    "CombinedOperationsQueue",
    "StandaloneJobs",
    "StoredOperationsQueue",
    "add_to_alert",
    "check_scope",
    "close_operation",
    "make",
    "operations",
    "put_operation",
    "record_manual_review",
    "stored_record",
    "temporary_errors",
]

log = logging.getLogger(__name__)

JOB_KINDS = ("payment_check", "stars_scan", "stars_refund")
SCHEDULED, RUNNING, DONE, FAILED = "scheduled", "running", "done", "failed"
LEASE = timedelta(minutes=10)
"""A claimed job not finished within this time is claimed again."""
MAX_BACKOFF = timedelta(hours=1)
GIVE_UP_AFTER = timedelta(days=2)
"""Temporary failures are retried this long; then the job or message fails into the queue."""

Handler = Callable[[JobRequest], Awaitable[None]]


# Shared by the row 2.4 modules


@contextmanager
def temporary_errors() -> Iterator[None]:
    """Database outages become `TemporaryFailure`: the update is retried, nothing is lost."""
    try:
        yield
    except OperationalError as error:
        raise TemporaryFailure("database unavailable") from error
    except DBAPIError as error:
        if error.connection_invalidated:
            raise TemporaryFailure("database connection lost") from error
        raise


def check_scope(ctx: StandaloneContext, s: ShopScope) -> None:
    """One installation serves one shop; anything else is not found (spec 8.2)."""
    if s.shop_id != ctx.scope.shop_id:
        raise NotFound()


def backoff(attempts: int, retry_after: float | None = None) -> timedelta:
    """Delay before the next attempt: the one asked for, else 1, 2, 4… minutes up to an hour."""
    if retry_after is not None and retry_after > 0:
        return timedelta(seconds=retry_after)
    return min(MAX_BACKOFF, timedelta(minutes=2 ** min(max(attempts - 1, 0), 6)))


def digest(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:40]


def utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


@contextmanager
def _transaction(db: Database) -> Iterator[Session]:
    """A transaction of `db`; joins the one already open in this thread, like `ctx.transaction`."""
    from vless_shopbot_infrastructure.db import active_transaction

    current = active_transaction.get()
    if current is not None and current[0] is db:
        yield current[1]
        return
    with db.transaction() as session:
        yield session


# Jobs


def job_key(job: JobRequest) -> str:
    if job.fact is not None:
        return "core-job:" + digest(job.kind, job.payment_id, "charge", job.fact.tg_charge_id or "")
    return "core-job:" + digest(job.kind, job.payment_id, utc(job.run_at).isoformat())


def job_payload(job: JobRequest) -> dict[str, Any]:
    payload: dict[str, Any] = {"payment_id": job.payment_id, "run_at": utc(job.run_at).isoformat()}
    if job.fact is not None:
        fact = job.fact
        payload["fact"] = {
            "source": fact.source,
            "paid_at": utc(fact.paid_at).isoformat(),
            "amount_kop": fact.amount_kop,
            "amount_stars": fact.amount_stars,
            "tg_charge_id": fact.tg_charge_id,
            "provider_payment_id": fact.provider_payment_id,
        }
    if job.payer is not None:
        payload["payer"] = job.payer
    return payload


def job_request(row: Job) -> JobRequest:
    """The `JobRequest` a row was scheduled from; `available_at` moves, `run_at` does not."""
    stored = row.payload.get("fact")
    fact = None
    if stored is not None:
        fact = PaymentFact(**{**stored, "paid_at": datetime.fromisoformat(stored["paid_at"])})
    return JobRequest(
        kind=row.kind,
        payment_id=row.payload["payment_id"],
        run_at=datetime.fromisoformat(row.payload["run_at"]),
        fact=fact,
        payer=row.payload.get("payer"),
    )


JOB_FAILED_HINT = (
    "Фоновая проверка платежа остановлена. Проверьте платёж у провайдера и в карточке "
    "пользователя; доступ и деньги эта запись не меняет."
)
JOB_LABELS = {
    "payment_check": "проверка оплаты",
    "stars_scan": "проверка оплаты звёздами",
    "stars_refund": "запись возврата звёзд",
}


def record_failed_job(session: Session, row: Job, at: datetime) -> OperationRecord:
    """A failed job of `JOB_KINDS` as a `job` record of the operations queue."""
    payload = row.payload if isinstance(row.payload, dict) else {}
    from vless_shopbot_core.jobs import UnconfirmedStarsPayment, unconfirmed_key

    from .outbox import announced_in
    from .support import BOT_ID

    # The core already told the owner about this very job through the outbox (`_give_up`):
    # the record stays in the queue, the monitor does not alert about it again (row 3.7). Only
    # this job's give-up counts, found by the core's exact key: same kind, same payment.
    announced = (
        row.last_error == UnconfirmedStarsPayment.__name__
        and bool(payload.get("payment_id"))
        and announced_in(session, unconfirmed_key(BOT_ID, row.kind, str(payload["payment_id"])))
    )
    return put_operation(
        session,
        announced=announced,
        record=OperationRecord(
            kind="job",
            id="core-job:" + row.id,
            state="failed",
            created_at=at,
            details=(
                ("Задача", JOB_LABELS.get(row.kind, row.kind)),
                ("Платёж", str(payload.get("payment_id", ""))),
                *_fact_details(payload),
                ("Попыток", str(row.attempts)),
                ("Последняя ошибка", row.last_error or ""),
            ),
            hint=JOB_FAILED_HINT,
            can_resolve=True,
        ),
    )


def _fact_details(payload: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """The Telegram charge of a kept stars fact, so the record alone is enough to act on."""
    fact = payload.get("fact")
    if not isinstance(fact, dict):
        return ()
    return (
        ("Списание Telegram", str(fact.get("tg_charge_id") or "")),
        ("Сумма", f"{fact.get('amount_stars')} ⭐"),
        ("Плательщик", str(payload.get("payer") or "")),
    )


@dataclass(frozen=True)
class _Claim:
    id: str
    attempts: int
    request: JobRequest


class StandaloneJobs:
    """`Jobs` of the installation over `v5_jobs`."""

    def __init__(self, ctx: StandaloneContext):
        self.ctx = ctx

    def __repr__(self) -> str:
        return "<StandaloneJobs>"

    async def schedule(self, s: ShopScope, job: JobRequest) -> None:
        """Queues the job for `run_at`; the same kind, payment and time is queued once."""
        check_scope(self.ctx, s)
        if job.kind not in JOB_KINDS:
            raise ValueError(f"unknown job kind {job.kind!r}")
        with temporary_errors():
            await self.ctx.run(self._schedule, job)

    def _schedule(self, job: JobRequest) -> None:
        run_at = utc(job.run_at)
        with self.ctx.transaction() as session:
            session.execute(
                insert(Job)
                .values(
                    id=str(uuid4()),
                    key=job_key(job),
                    kind=job.kind,
                    account_id=None,
                    payload=job_payload(job),
                    state=SCHEDULED,
                    attempts=0,
                    available_at=run_at,
                )
                .on_conflict_do_nothing(index_elements=[Job.key])
            )

    async def run_due(self, handler: Handler, limit: int = 20) -> int:
        """Runs due jobs through `handler`; returns how many finished.

        A `TemporaryFailure` puts the job back with a delay until `GIVE_UP_AFTER` past its
        `run_at`; any other error fails it at once. A failed job is a record of the queue.
        Each tick also runs the main balance's pass over «top up and pay» left due or untold
        (row 2.6, `Balance.run_due`): a topup credited by the old recovery has nobody else.
        """
        await self._balance_pass(limit)
        with temporary_errors():
            claims = await self.ctx.run(self._claim, limit)
        done = 0
        for claim in claims:
            try:
                await handler(claim.request)
            except TemporaryFailure as error:
                outcome: tuple[str, str | None, float | None] = (
                    SCHEDULED,
                    "temporary_failure",
                    error.retry_after,
                )
            except Exception as error:
                log.error(
                    "operation=standalone_job kind=%s error_type=%s",
                    claim.request.kind,
                    type(error).__name__,
                )
                outcome = (FAILED, type(error).__name__, None)
            else:
                outcome = (DONE, None, None)
                done += 1
            with temporary_errors():
                await self.ctx.run(self._finish, claim, *outcome)
        return done

    async def _balance_pass(self, limit: int) -> None:
        balance = self.ctx.ports.get("balance")
        run_due = getattr(balance, "run_due", None)
        if run_due is None:  # not built, or a stub
            return
        try:
            await run_due(self.ctx.scope, limit)
        except Exception as error:  # the jobs still run
            log.error("operation=then_pay_pass error_type=%s", type(error).__name__)

    def _claim(self, limit: int) -> list[_Claim]:
        moment = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            rows = session.scalars(
                select(Job)
                .where(
                    Job.kind.in_(JOB_KINDS),
                    Job.state.in_([SCHEDULED, RUNNING]),
                    Job.available_at <= moment,
                )
                .order_by(Job.available_at, Job.id)
                .limit(max(1, min(limit, 100)))
                .with_for_update(skip_locked=True)
            ).all()
            claims = []
            for row in rows:
                row.attempts += 1
                try:
                    request = job_request(row)
                except Exception as error:
                    # A payload this version cannot read (written by another version): the row
                    # fails alone into the queue, which alerts the owner; the others still run.
                    log.error(
                        "operation=standalone_job kind=%s result=unreadable error_type=%s",
                        row.kind,
                        type(error).__name__,
                    )
                    row.state, row.last_error = FAILED, "unreadable_payload"
                    record_failed_job(session, row, moment)
                    continue
                row.state, row.available_at = RUNNING, moment + LEASE
                claims.append(_Claim(row.id, row.attempts, request))
            return claims

    def _finish(
        self, claim: _Claim, state: str, error: str | None, retry_after: float | None
    ) -> None:
        moment = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            row = session.scalar(select(Job).where(Job.id == claim.id).with_for_update())
            if row is None or row.state != RUNNING or row.attempts != claim.attempts:
                return  # the lease ran out and another worker owns the job now
            if state == SCHEDULED and moment - utc(claim.request.run_at) > GIVE_UP_AFTER:
                state = FAILED
            row.state, row.last_error = state, error
            if state == SCHEDULED:
                row.available_at = moment + backoff(row.attempts, retry_after)
            elif state == FAILED:
                record_failed_job(session, row, moment)


# Operations queue: records the ports write themselves


RECORD_PREFIX = "operation-record:"
REVIEW_HINT = "Спор после выигранного спора: проверьте его у провайдера и решите вручную."
REVIEW_REASONS = {"dispute_after_win": "спор после выигранного спора"}


def record_key(kind: str, identifier: str) -> str:
    return RECORD_PREFIX + digest(kind, identifier)


def _dump(record: OperationRecord) -> dict[str, Any]:
    return {
        "version": 1,
        "kind": record.kind,
        "id": record.id,
        "state": record.state,
        "created_at": utc(record.created_at).isoformat(),
        "details": [list(pair) for pair in record.details],
        "hint": record.hint,
        "token": record.token,
        "can_resolve": record.can_resolve,
        "resolved": record.resolved,
    }


def _load(value: dict[str, Any]) -> OperationRecord:
    return OperationRecord(
        kind=value["kind"],
        id=value["id"],
        state=value["state"],
        created_at=datetime.fromisoformat(value["created_at"]),
        details=tuple((str(label), str(text)) for label, text in value.get("details", ())),
        hint=value.get("hint", ""),
        token=value.get("token"),
        can_resolve=bool(value.get("can_resolve")),
        resolved=bool(value.get("resolved")),
    )


def _token() -> str:
    return "v" + uuid4().hex[:16]


def put_operation(
    session: Session, record: OperationRecord, *, reopen: bool = False, announced: bool = False
) -> OperationRecord:
    """Writes a record into the queue in the caller's transaction and returns it as stored.

    A record without a token gets one. Writing a record that differs from the stored one in
    state, details or hint opens it again with a new token, as a changed legacy record returns
    to the queue; writing the same record again changes nothing, unless `reopen` asks to bring
    a resolved one back because its cause happened again.

    `announced` marks a record the owner was already told about by a direct message: it is
    listed and counted, but the monitor does not alert about it (row 3.7).
    """
    if record.kind not in KINDS or not 1 <= len(record.id) <= 64:
        raise ValueError("operation record needs a known kind and an id of 1–64 characters")
    key = record_key(record.kind, record.id)
    row = session.scalar(select(Setting).where(Setting.key == key).with_for_update())
    if row is not None:
        stored = _load(row.value)
        same = (stored.state, stored.details, stored.hint) == (
            record.state,
            record.details,
            record.hint,
        )
        if same and (record.token is None or record.token == stored.token):
            if not (reopen and stored.resolved):
                return stored
            record = replace(record, token=None)
        record = replace(record, created_at=stored.created_at, resolved=False)
    if record.token is None:
        record = replace(record, token=_token())
    value = _dump(record) | ({"announced": True} if announced else {})
    if row is None:
        session.add(Setting(key=key, value=value))
    else:
        row.value = value
    session.flush()
    return record


def record_manual_review(session: Session, review: ManualReview, at: datetime) -> OperationRecord:
    """Puts a provider event the money rules did not process into the queue (plan 3.5).

    Kind `payment_event`, state `manual_review`; the id is `<payment>:<event ref>` when it fits
    64 characters. A repeat of the same event keeps the record as it is, resolved or not.
    """
    identifier = f"{review.payment_id}:{review.ref}"
    if len(identifier) > 64:
        identifier = "review:" + digest(review.payment_id, review.ref)
    reason = REVIEW_REASONS.get(review.reason, review.reason)
    record = OperationRecord(
        kind="payment_event",
        id=identifier,
        state="manual_review",
        created_at=at,
        details=(("Платёж", review.payment_id), ("Событие", review.ref), ("Причина", reason)),
        hint=REVIEW_HINT,
        can_resolve=True,
    )
    return put_operation(session, record)


def stored_record(session: Session, kind: str, identifier: str) -> OperationRecord | None:
    """A stored record as it is now, resolved or not; None if there is none."""
    row = session.get(Setting, record_key(kind, identifier), populate_existing=True)
    return _load(row.value) if row is not None else None


def close_operation(session: Session, kind: str, identifier: str) -> None:
    """The record leaves the queue by itself, its cause gone, like a legacy record does."""
    row = session.get(Setting, record_key(kind, identifier))
    if row is not None:
        record = _load(row.value)
        if not record.resolved:
            row.value = _dump(replace(record, resolved=True))


def open_records_in(session: Session) -> list[OperationRecord]:
    """Stored records still in the queue (not marked «Решено» since their last change)."""
    return [record for record, _ in _open_in(session)]


def _open_in(session: Session) -> list[tuple[OperationRecord, bool]]:
    """Open stored records, each with whether the owner was already told about it."""
    rows = session.scalars(select(Setting).where(Setting.key.startswith(RECORD_PREFIX)))
    loaded = ((_load(row.value), bool(row.value.get("announced"))) for row in rows)
    return [(record, announced) for record, announced in loaded if not record.resolved]


def _stale() -> DomainError:
    return DomainError(
        "operation_review_stale",
        "Запись изменилась. Обновите очередь и проверьте её заново.",
        409,
    )


class StoredOperationsQueue:
    """`OperationsQueue` over the records the standalone ports wrote (plan 3.5).

    Same rules as the legacy queue: «Решено» needs the current version token, writes a
    `v5_audit` journal row and changes nothing in money or access; the record leaves the queue
    and comes back when it is written again with a change. Permissions are the caller's:
    `CombinedOperationsQueue` checks them for the web page.
    """

    def __init__(self, db: Database, clock: Clock | None = None):
        self.db, self.clock = db, clock or SystemClock()

    def __repr__(self) -> str:
        return "<StoredOperationsQueue>"

    def _journal(
        self, session: Session, limit: int, kind: str | None = None, identifier: str | None = None
    ) -> tuple[ResolutionEntry, ...]:
        from vless_shopbot_infrastructure.operations_queue import ACTIONS, KIND_BY_ACTION

        query = (
            select(Audit)
            .where(Audit.details["stored_operation"].as_boolean().is_(True))
            .order_by(Audit.created_at.desc(), Audit.id)
            .limit(limit)
        )
        if kind is not None:
            query = query.where(Audit.action == ACTIONS[kind], Audit.target == identifier)
        entries = []
        for audit in session.scalars(query):
            actor = str(audit.details.get("actor", ""))
            entries.append(
                ResolutionEntry(
                    actor=actor,
                    actor_label=str(audit.details.get("actor_label", actor)),
                    at=utc(audit.created_at),
                    comment=audit.reason or "",
                    kind=KIND_BY_ACTION[audit.action],
                    id=audit.target,
                )
            )
        return tuple(entries)

    def list(self, filter: OperationFilter) -> OperationsPage:
        with _transaction(self.db) as session:
            records = open_records_in(session)
            recent = self._journal(session, 10)
        page, cursor = paginate(records, filter)
        # Like the legacy queue: states and since narrow the counts, kinds do not.
        counted = OperationFilter(states=filter.states, since=filter.since)
        counts = {kind: 0 for kind in KINDS}
        for record in records:
            if counted.matches(record):
                counts[record.kind] += 1
        return OperationsPage(
            records=page,
            counts=counts,
            checked_at=self.clock.now(),
            next_cursor=cursor,
            recent=recent,
        )

    def get(self, kind: str, id: str) -> OperationDetail | None:
        if kind not in KINDS or not isinstance(id, str) or not 1 <= len(id) <= 64:
            return None
        with _transaction(self.db) as session:
            row = session.get(Setting, record_key(kind, id))
            if row is None:
                return None
            journal = self._journal(session, 20, kind, id)
        return OperationDetail(
            record=_load(row.value), checked_at=self.clock.now(), journal=journal
        )

    def resolve(self, resolution: Resolution) -> ResolutionEntry:
        """Closes the record or raises `operation_review_stale` and writes nothing."""
        from vless_shopbot_infrastructure.operations_queue import ACTIONS

        key = record_key(resolution.kind, resolution.id)
        with _transaction(self.db) as session:
            row = session.scalar(select(Setting).where(Setting.key == key).with_for_update())
            if row is None:
                raise DomainError("not_found", "Запись не найдена.", 404, next_action="back")
            record = _load(row.value)
            if record.resolved or record.token != resolution.token:
                raise _stale()
            if not record.can_resolve:
                raise DomainError(
                    "operation_not_resolvable",
                    "Эту запись нельзя закрыть вручную. Она уйдёт из очереди, когда операция "
                    "завершится.",
                    409,
                )
            actor, label = _actor(session, resolution.actor)
            moment = self.clock.now()
            row.value = _dump(replace(record, resolved=True))
            session.add(
                Audit(
                    actor_id=int(actor) if actor.isdigit() else None,
                    action=ACTIONS[record.kind],
                    target=record.id,
                    reason=resolution.comment,
                    details={
                        "stored_operation": True,
                        "actor": actor,
                        "actor_label": label,
                        "token": record.token,
                    },
                    created_at=moment,
                )
            )
        return ResolutionEntry(
            actor=actor,
            actor_label=label,
            at=moment,
            comment=resolution.comment,
            kind=record.kind,
            id=record.id,
        )


def _actor(session: Session, actor: int | str) -> tuple[str, str]:
    """The actor id and the label the journal shows, as the legacy queue labels accounts."""
    text = str(actor)
    if not text.isdigit():
        return text, text
    account = session.get(Account, int(text))
    if account and account.telegram_username:
        return text, "@" + account.telegram_username
    if account and account.telegram_id:
        return text, f"Telegram {account.telegram_id}"
    return text, f"Аккаунт {text}"


class CombinedOperationsQueue:
    """The `/operations` page: legacy monitor records and stored records in one queue.

    The legacy queue checks the viewer's `operations_manage` on every call; a stored record is
    read or closed only after that check. Both sides page from the same cursor, so the merged
    page is the newest `limit` records of the union. Stored ids never collide with legacy ones:
    they are `core-job:<id>`, `outbox:<id>` or `<payment>:<event>`.
    """

    def __init__(self, legacy: Any, stored: StoredOperationsQueue):
        self.legacy, self.stored = legacy, stored

    def list(self, filter: OperationFilter) -> OperationsPage:
        legacy = self.legacy.list(filter)
        stored = self.stored.list(filter)
        merged = sorted((*legacy.records, *stored.records), key=lambda r: r.sort_key)
        page = tuple(merged[: filter.limit])
        more = bool(legacy.next_cursor or stored.next_cursor) or len(merged) > filter.limit
        counts = {kind: legacy.counts.get(kind, 0) + stored.counts.get(kind, 0) for kind in KINDS}
        return OperationsPage(
            records=page,
            counts=counts,
            checked_at=legacy.checked_at,
            next_cursor=encode_cursor(page[-1]) if more and page else None,
            truncated=legacy.truncated,
            # The legacy journal reads the same audit actions, so it shows stored ones too.
            recent=legacy.recent,
        )

    def get(self, kind: str, id: str) -> OperationDetail | None:
        found = self.legacy.get(kind, id)
        return found if found is not None else self.stored.get(kind, id)

    def resolve(self, resolution: Resolution) -> ResolutionEntry:
        with self.legacy.db.transaction() as session:
            self.legacy._require(session)
        if self.stored.get(resolution.kind, resolution.id) is not None:
            return self.stored.resolve(resolution)
        return self.legacy.resolve(resolution)


def add_to_alert(
    session: Session, snapshot: dict[str, Any], not_before: datetime, moment: datetime, shown: int
) -> dict[str, Any]:
    """The owner alert snapshot of `OperationalMonitor` with the open stored records added.

    Stored records count, get labels (a new or changed record alerts again) and join the list of
    the newest records, in the item form of `OperationalMonitor.rows_in`. An announced record
    gets no label: the owner already has a message about it, so it never alerts by itself.
    """
    opened = [(r, a) for r, a in _open_in(session) if utc(r.created_at) >= utc(not_before)]
    records = [record for record, _ in opened]
    announced = {record.kind + ":" + record.id for record, told in opened if told}
    if not records:
        return snapshot
    counts = dict(snapshot["counts"])
    labels = list(snapshot.get("labels", []))
    label_since = dict(snapshot.get("label_since", {}))
    items = list(snapshot["items"])
    for record in records:
        since = utc(record.created_at)
        counts[record.kind] = counts.get(record.kind, 0) + 1
        if record.kind + ":" + record.id not in announced:
            label = f"{record.kind}:{record.id}:{record.state}:{record.token}"
            labels.append(label)
            label_since[label] = since
        items.append(
            {
                "key": record.kind + ":" + record.id,
                "kind": record.kind,
                "reference": record.id,
                "order_id": None,
                "state": record.state,
                "age_seconds": max(0, int((moment - since).total_seconds())),
                "since": since.isoformat(),
                "reason": record.hint,
                "retry_kind": None,
                "can_acknowledge": record.can_resolve,
                "ack_token": record.token,
            }
        )
    items.sort(key=lambda item: (item["age_seconds"], item["key"]))
    return snapshot | {
        "counts": counts,
        "labels": sorted(labels),
        "label_since": label_since,
        "items": items[:shown],
        "signal_count": snapshot["signal_count"] + len(records),
    }


def operations(ctx: StandaloneContext) -> StoredOperationsQueue:
    """The queue of records the standalone ports wrote."""
    return StoredOperationsQueue(ctx.db, ctx.clock)


def make(ctx: StandaloneContext) -> StandaloneJobs:
    return StandaloneJobs(ctx)
