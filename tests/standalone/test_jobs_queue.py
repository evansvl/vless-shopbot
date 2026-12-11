"""Standalone `Jobs` and the stored operations queue on Postgres (plan 3.3 row 2.4, 3.5)."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from shop_bot.standalone import StandaloneContext, jobs
from vless_shopbot_core.errors import DomainError, NotFound, TemporaryFailure
from vless_shopbot_core.models import JobRequest, OwnerEvent, PaymentFact, ShopScope
from vless_shopbot_core.money.review import ManualReview
from vless_shopbot_core.operations import OperationFilter, Resolution
from vless_shopbot_infrastructure.admin import Admin
from vless_shopbot_infrastructure.db import Account, Audit, Database, Job, Notification
from vless_shopbot_infrastructure.operational_monitor import OperationalMonitor
from vless_shopbot_infrastructure.operations_queue import StandaloneOperationsQueue

from .harness import ManualClock
from .races import race

SCOPE = ShopScope(
    shop_id="example-instance", bot_id="shop", bot_code="std001", tg_bot_id=7_100_000_001
)
FOREIGN = ShopScope(
    shop_id="other-instance", bot_id="shop", bot_code="std002", tg_bot_id=7_100_000_002
)


@pytest.fixture
def ctx(standalone_database):
    db = Database(standalone_database)
    yield StandaloneContext(db=db, scope=SCOPE, clock=ManualClock(), env={})
    db.engine.dispose()


def job_rows(ctx):
    with ctx.db.transaction() as session:
        return session.scalars(
            select(Job).where(Job.kind.in_(jobs.JOB_KINDS)).order_by(Job.available_at)
        ).all()


def request(ctx, kind="payment_check", payment="example-payment", after=timedelta()):
    return JobRequest(kind=kind, payment_id=payment, run_at=ctx.clock.now() + after)


# Jobs


async def test_schedule_is_idempotent_and_keeps_run_at(ctx):
    port = jobs.make(ctx)
    wanted = [
        request(ctx, after=timedelta(minutes=1)),
        request(ctx, after=timedelta(minutes=3)),
        request(ctx, kind="stars_scan", after=timedelta(minutes=1)),
    ]
    for job in (wanted[0], *wanted):
        await port.schedule(SCOPE, job)
    rows = job_rows(ctx)
    assert len(rows) == 3 and {r.state for r in rows} == {"scheduled"}
    assert {jobs.job_request(row) for row in rows} == set(wanted)


async def test_concurrent_schedules_write_one_job(ctx):
    port = jobs.make(ctx)
    job = request(ctx)
    outcomes = await race(lambda: port.schedule(SCOPE, job), lambda: port.schedule(SCOPE, job))
    assert all(o.ok for o in outcomes), outcomes
    assert len(job_rows(ctx)) == 1


async def test_foreign_scope_is_not_found(ctx):
    with pytest.raises(NotFound):
        await jobs.make(ctx).schedule(FOREIGN, request(ctx))
    assert job_rows(ctx) == []


async def test_run_due_runs_due_jobs_once(ctx):
    port = jobs.make(ctx)
    now, later = (
        request(ctx, payment="example-now"),
        request(ctx, payment="example-later", after=timedelta(minutes=10)),
    )
    await port.schedule(SCOPE, now)
    await port.schedule(SCOPE, later)
    ran = []

    async def handler(job):
        ran.append(job)

    assert await port.run_due(handler) == 1
    assert await port.run_due(handler) == 0
    ctx.clock.advance(timedelta(minutes=10))
    assert await port.run_due(handler) == 1
    assert ran == [now, later]
    assert {r.state for r in job_rows(ctx)} == {"done"}
    await port.schedule(SCOPE, now)  # a repeat after it ran is the same job
    assert await port.run_due(handler) == 0


async def test_temporary_failure_reschedules_and_errors_fail(ctx):
    port = jobs.make(ctx)
    await port.schedule(SCOPE, request(ctx, payment="example-temporary"))
    await port.schedule(SCOPE, request(ctx, payment="example-broken"))

    async def handler(job):
        if job.payment_id == "example-temporary":
            raise TemporaryFailure("example outage", retry_after=90)
        raise RuntimeError("example bug")

    assert await port.run_due(handler) == 0
    rows = {r.payload["payment_id"]: r for r in job_rows(ctx)}
    temporary, broken = rows["example-temporary"], rows["example-broken"]
    assert (temporary.state, temporary.last_error) == ("scheduled", "temporary_failure")
    assert temporary.available_at == ctx.clock.now() + timedelta(seconds=90)
    assert (broken.state, broken.last_error) == ("failed", "RuntimeError")


async def test_a_job_is_retried_for_two_days_then_fails_into_the_queue(ctx):
    port = jobs.make(ctx)
    await port.schedule(SCOPE, request(ctx))

    async def handler(job):
        raise TemporaryFailure()

    for _ in range(48):
        await port.run_due(handler)
        ctx.clock.advance(jobs.MAX_BACKOFF)
    [row] = job_rows(ctx)
    assert row.state == "scheduled" and row.attempts == 48
    assert jobs.operations(ctx).list(OperationFilter()).records == ()
    ctx.clock.advance(jobs.MAX_BACKOFF)
    await port.run_due(handler)
    [row] = job_rows(ctx)
    assert row.state == "failed"
    [record] = jobs.operations(ctx).list(OperationFilter(kinds=("job",))).records
    assert (record.id, record.state) == ("core-job:" + row.id, "failed")
    assert ("Платёж", "example-payment") in record.details


async def test_a_broken_job_is_visible_at_once(ctx):
    port = jobs.make(ctx)
    await port.schedule(SCOPE, request(ctx, kind="stars_scan"))

    async def handler(job):
        raise RuntimeError("example bug")

    await port.run_due(handler)
    [record] = jobs.operations(ctx).list(OperationFilter()).records
    assert ("Последняя ошибка", "RuntimeError") in record.details


async def test_a_worker_that_died_leaves_the_job_after_the_lease(ctx):
    port = jobs.make(ctx)
    await port.schedule(SCOPE, request(ctx))
    assert len(port._claim(10)) == 1  # claimed, then the worker died
    ran = []

    async def handler(job):
        ran.append(job)

    assert await port.run_due(handler) == 0
    ctx.clock.advance(jobs.LEASE)
    assert await port.run_due(handler) == 1 and len(ran) == 1


# Operations queue


REVIEW = ManualReview("example-payment", "dp_example_1", "dispute_after_win")


def record_review(ctx, review=REVIEW):
    with ctx.db.transaction() as session:
        return jobs.record_manual_review(session, review, ctx.clock.now())


def test_manual_review_is_a_payment_event_in_the_queue(ctx):
    queue = jobs.operations(ctx)
    record = record_review(ctx)
    assert record_review(ctx) == record, "a repeat of the event changes nothing"
    page = queue.list(OperationFilter(kinds=("payment_event",)))
    [listed] = page.records
    assert (listed.kind, listed.id, listed.state) == (
        "payment_event",
        "example-payment:dp_example_1",
        "manual_review",
    )
    assert ("Платёж", "example-payment") in listed.details and listed.can_resolve
    assert page.counts["payment_event"] == 1 and page.counts["job"] == 0
    assert queue.list(OperationFilter(states=("failed",))).records == ()


def test_long_ids_are_hashed_and_keep_the_event_in_details(ctx):
    review = ManualReview("p" * 40, "d" * 40, "dispute_after_win")
    record = record_review(ctx, review)
    assert len(record.id) <= 64 and ("Событие", "d" * 40) in record.details


def test_resolve_needs_the_current_token_and_writes_the_journal(ctx):
    queue = jobs.operations(ctx)
    record = record_review(ctx)
    with pytest.raises(DomainError) as caught:
        queue.resolve(Resolution("payment_event", record.id, "v-stale", "owner"))
    assert caught.value.code == "operation_review_stale"
    entry = queue.resolve(
        Resolution("payment_event", record.id, record.token, 1_000_000_001, "Проверено")
    )
    assert (entry.kind, entry.id, entry.comment) == ("payment_event", record.id, "Проверено")
    assert entry.actor_label == "Аккаунт 1000000001"
    assert queue.list(OperationFilter()).records == ()
    detail = queue.get("payment_event", record.id)
    assert detail.record.resolved and detail.journal == (entry,)
    with pytest.raises(DomainError):
        queue.resolve(Resolution("payment_event", record.id, record.token, "owner"))
    with ctx.db.transaction() as session:
        [audit] = session.scalars(select(Audit)).all()
        assert (audit.action, audit.target) == ("payment_event_reviewed", record.id)
    assert queue.list(OperationFilter()).recent == (entry,)


def test_a_changed_record_comes_back_with_a_new_token(ctx):
    queue = jobs.operations(ctx)
    record = record_review(ctx)
    queue.resolve(Resolution("payment_event", record.id, record.token, "owner"))
    record_review(ctx)
    assert queue.list(OperationFilter()).records == (), "the same event stays resolved"
    with ctx.db.transaction() as session:
        changed = jobs.put_operation(session, replace(record, state="review", token=None))
    assert changed.token != record.token and not changed.resolved
    assert [r.id for r in queue.list(OperationFilter()).records] == [record.id]


def test_missing_record_is_none_or_not_found(ctx):
    queue = jobs.operations(ctx)
    assert queue.get("job", "job-example-missing") is None
    with pytest.raises(DomainError) as caught:
        queue.resolve(Resolution("job", "job-example-missing", "v1", "owner"))
    assert caught.value.code == "not_found"


# The /operations page and the owner signal

OWNER_TG = 7_000_000_001


@pytest.fixture
def staff(ctx):
    """The owner account and the settings the legacy queue and the monitor read."""
    with ctx.db.transaction() as session:
        owner = Account(telegram_id=OWNER_TG)
        session.add(owner)
        session.flush()
        owner_id = owner.id
    config = SimpleNamespace(
        owner_id=str(OWNER_TG),
        current_admin_ids=lambda: (str(OWNER_TG),),
        admin_telegram_allowlist=(),
        test_telegram_recipients="",
        email_allowlist=[],
        webhook_base_url=None,
    )
    return SimpleNamespace(id=owner_id, config=config)


def page_queue(ctx, staff, viewer=None):
    """The queue as `/operations` builds it (`shop_bot/web/routes/operations.py`)."""
    accounts = SimpleNamespace(db=ctx.db, settings=staff.config)
    admin = Admin(SimpleNamespace(db=ctx.db, accounts=accounts), guard=None)
    legacy = StandaloneOperationsQueue(admin, viewer or staff.id)
    return jobs.CombinedOperationsQueue(legacy, jobs.StoredOperationsQueue(ctx.db, ctx.clock))


def add_legacy_job(ctx, age=timedelta(minutes=30)):
    with ctx.db.transaction() as session:
        job = Job(
            key="provision:example-order",
            kind="provision",
            payload={"subscription_id": "example-sub"},
            state="review",
            attempts=1,
            available_at=ctx.clock.now() - age,
        )
        session.add(job)
        session.flush()
        return job.id


def test_operations_page_shows_legacy_and_stored_records(ctx, staff):
    legacy_id = add_legacy_job(ctx)
    review = record_review(ctx)
    queue = page_queue(ctx, staff)
    page = queue.list(OperationFilter())
    assert [(r.kind, r.id) for r in page.records] == [
        ("payment_event", review.id),
        ("job", legacy_id),
    ]
    assert page.counts["payment_event"] == 1 and page.counts["job"] == 1
    first = queue.list(OperationFilter(limit=1))
    assert [r.id for r in first.records] == [review.id] and first.next_cursor
    second = queue.list(OperationFilter(limit=1, cursor=first.next_cursor))
    assert [r.id for r in second.records] == [legacy_id] and second.next_cursor is None
    detail = queue.get("payment_event", review.id)
    assert detail.record.state == "manual_review"
    entry = queue.resolve(Resolution("payment_event", review.id, review.token, staff.id, "Ок"))
    assert entry.actor == str(staff.id)
    assert [r.id for r in queue.list(OperationFilter()).records] == [legacy_id]
    assert entry in queue.list(OperationFilter()).recent


def test_only_staff_see_and_close_stored_records(ctx, staff):
    review = record_review(ctx)
    with ctx.db.transaction() as session:
        stranger = Account(telegram_id=900_999)
        session.add(stranger)
        session.flush()
        stranger_id = stranger.id
    queue = page_queue(ctx, staff, viewer=stranger_id)
    with pytest.raises(DomainError):
        queue.list(OperationFilter())
    with pytest.raises(DomainError):
        queue.get("payment_event", review.id)
    with pytest.raises(DomainError):
        queue.resolve(Resolution("payment_event", review.id, review.token, stranger_id))
    assert jobs.operations(ctx).get("payment_event", review.id).record.resolved is False


def alerts(ctx):
    with ctx.db.transaction() as session:
        return list(
            session.scalars(
                select(Notification.body)
                .where(Notification.kind == "operational_alert")
                .order_by(Notification.created_at)
            )
        )


def test_owner_signal_counts_stored_records(ctx, staff):
    monitor = OperationalMonitor(ctx.db, staff.config)
    assert monitor.notify_owner() == 0
    review = record_review(ctx)
    assert monitor.notify_owner() == 1
    [body] = alerts(ctx)
    assert "Записей, требующих внимания: 1." in body and "Платёжные события: 1" in body
    assert "Платёжное событие exampl · на проверке" in body
    assert monitor.notify_owner() == 0, "the same record is announced once"
    jobs.operations(ctx).resolve(Resolution("payment_event", review.id, review.token, "owner"))
    assert monitor.notify_owner() == 0, "a resolved record is no news"


# Kept stars facts (row 3.5 review M1, M2)


def kept(ctx, charge="stxExample1", kind="stars_scan", payment="example-payment", after=None):
    fact = PaymentFact(
        source="stars", paid_at=ctx.clock.now(), amount_stars=50, tg_charge_id=charge
    )
    run_at = ctx.clock.now() + (after or timedelta())
    return JobRequest(kind=kind, payment_id=payment, run_at=run_at, fact=fact, payer=1_000_001)


async def test_a_kept_fact_survives_in_the_job_and_is_one_job_per_charge(ctx):
    port = jobs.make(ctx)
    first = kept(ctx)
    await port.schedule(SCOPE, first)
    # Telegram never repeats it, but a repeat of our handler (another time) is one job.
    await port.schedule(SCOPE, kept(ctx, after=timedelta(minutes=5)))
    await port.schedule(SCOPE, kept(ctx, charge="stxExample2"))
    await port.schedule(SCOPE, kept(ctx, kind="stars_refund"))
    rows = job_rows(ctx)
    assert len(rows) == 3
    restored = {jobs.job_request(row) for row in rows}
    assert first in restored
    assert {(job.kind, job.fact.tg_charge_id, job.payer) for job in restored} == {
        ("stars_scan", "stxExample1", 1_000_001),
        ("stars_scan", "stxExample2", 1_000_001),
        ("stars_refund", "stxExample1", 1_000_001),
    }


async def test_a_job_without_a_fact_keeps_its_old_key(ctx):
    """Jobs queued before the fact was added keep their key, so nothing is queued twice."""
    job = request(ctx, kind="stars_scan")
    assert jobs.job_key(job) == "core-job:" + jobs.digest(
        job.kind, job.payment_id, jobs.utc(job.run_at).isoformat()
    )


@pytest.mark.parametrize(
    "fact",
    [
        {"source": "stars", "paid_at": "2026-12-01T09:00:00+00:00", "from_another_version": 1},
        {"source": "stars", "paid_at": "not a date"},
        "not a mapping",
    ],
)
async def test_an_unreadable_job_fails_alone_and_the_others_run(ctx, fact):
    """Review R2: a payload of another version is a queue record; the tick goes on."""
    port = jobs.make(ctx)
    await port.schedule(SCOPE, kept(ctx, charge="stxExampleBad"))
    await port.schedule(SCOPE, request(ctx))
    with ctx.db.transaction() as session:
        row = session.scalar(select(Job).where(Job.payload["fact"].isnot(None)))
        row.payload = {**row.payload, "fact": fact}
    ran = []

    async def handler(job):
        ran.append(job)

    assert await port.run_due(handler) == 1
    assert [job.kind for job in ran] == ["payment_check"]
    states = {row.kind: row.state for row in job_rows(ctx)}
    assert states == {"stars_scan": "failed", "payment_check": "done"}
    [record] = jobs.operations(ctx).list(OperationFilter(kinds=("job",))).records
    assert ("Платёж", "example-payment") in record.details
    assert ("Последняя ошибка", "unreadable_payload") in record.details
    assert await port.run_due(handler) == 0


# One owner message per incident (row 3.7, commit 3)


def gave_up(ctx, outbox_port):
    """`run_due` with the core's handler: a stars scan without a payer gives up at once."""
    from vless_shopbot_core.jobs import run_job

    backends = SimpleNamespace(outbox=outbox_port)
    return lambda job: run_job(backends, SCOPE, job)


def owner_rows(ctx):
    from shop_bot.standalone import outbox

    with ctx.db.transaction() as session:
        return [
            row.payload["event"]
            for row in session.scalars(select(Job).where(Job.kind == outbox.KIND))
            if row.payload["to"] == "owner"
        ]


async def test_a_stars_give_up_is_one_owner_message_not_a_monitor_alert_too(ctx, staff):
    from shop_bot.standalone import outbox

    port = jobs.make(ctx)
    await port.schedule(SCOPE, request(ctx, kind="stars_scan"))
    assert await port.run_due(gave_up(ctx, outbox.make(ctx))) == 0

    [event] = owner_rows(ctx)
    assert (event["kind"], event["subject_id"]) == (
        "operations_attention",
        "payment:example-payment",
    )
    [record] = jobs.operations(ctx).list(OperationFilter(kinds=("job",))).records
    assert ("Платёж", "example-payment") in record.details  # still in the queue
    monitor = OperationalMonitor(ctx.db, staff.config)
    assert monitor.notify_owner() == 0
    assert monitor.notify_owner() == 0
    assert alerts(ctx) == []


async def test_a_give_up_whose_owner_message_failed_alerts_through_the_monitor(ctx, staff):
    from shop_bot.standalone import outbox

    class Down:
        async def to_owner(self, s, event, request_key):
            raise TemporaryFailure("database down")

    port = jobs.make(ctx)
    await port.schedule(SCOPE, request(ctx, kind="stars_scan"))
    # Another payment's owner message does not silence this one.
    await outbox.make(ctx).to_owner(
        SCOPE,
        OwnerEvent(kind="operations_attention", subject_id="payment:other-payment"),
        "example-other",
    )
    assert await port.run_due(gave_up(ctx, Down())) == 0

    monitor = OperationalMonitor(ctx.db, staff.config)
    assert monitor.notify_owner() == 1
    [body] = alerts(ctx)
    assert "Записей, требующих внимания: 1." in body
    assert monitor.notify_owner() == 0


async def test_a_failed_owner_message_alerts_through_the_monitor(ctx, staff):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import SendMessage

    from shop_bot.standalone import outbox
    from vless_shopbot_core.settings import InstallSettings
    from vless_shopbot_core.settings.schema import TelegramInstall

    class Refusing:
        token = "1234567890:" + "a" * 35

        async def send_message(self, *args, **kwargs):
            raise TelegramBadRequest(
                SendMessage(chat_id=1, text="x"), "Bad Request: chat not found"
            )

        async def get_me(self):
            return None

    class Source:
        async def install(self):
            return InstallSettings(telegram=TelegramInstall(admin_ids=[OWNER_TG])), ()

    sender = replace(ctx, bot=Refusing())
    sender.ports["settings"] = Source()
    port = jobs.make(ctx)
    await port.schedule(SCOPE, request(ctx, kind="stars_scan"))
    assert await port.run_due(gave_up(ctx, outbox.make(ctx))) == 0
    assert await outbox.make(sender).deliver_due() == 0

    monitor = OperationalMonitor(ctx.db, staff.config)
    assert monitor.notify_owner() == 1
    [body] = alerts(ctx)
    assert "Записей, требующих внимания: 2." in body  # the failed job and the failed message
    assert monitor.notify_owner() == 0


# Review of 97343cd: the mark needs this job's own give-up message, by its exact key


class _Down:
    async def to_owner(self, s, event, request_key):
        raise TemporaryFailure("database down")


async def test_an_earlier_scan_message_does_not_hide_a_later_refund_give_up(ctx, staff):
    from shop_bot.standalone import outbox

    port = jobs.make(ctx)
    await port.schedule(SCOPE, request(ctx, kind="stars_scan"))
    assert await port.run_due(gave_up(ctx, outbox.make(ctx))) == 0
    await port.schedule(SCOPE, request(ctx, kind="stars_refund"))
    assert await port.run_due(gave_up(ctx, _Down())) == 0

    monitor = OperationalMonitor(ctx.db, staff.config)
    assert monitor.notify_owner() == 1  # the refund, the scan was told through the outbox
    assert len(owner_rows(ctx)) == 1


async def test_a_job_that_failed_otherwise_is_not_marked_by_an_earlier_give_up(ctx, staff):
    from shop_bot.standalone import outbox

    port = jobs.make(ctx)
    await port.schedule(SCOPE, request(ctx, kind="stars_scan"))
    assert await port.run_due(gave_up(ctx, outbox.make(ctx))) == 0
    await port.schedule(SCOPE, request(ctx, kind="stars_scan", after=timedelta(seconds=-1)))

    async def broken(job):
        raise ValueError("a bug, not a give-up")

    assert await port.run_due(broken) == 0
    monitor = OperationalMonitor(ctx.db, staff.config)
    assert monitor.notify_owner() == 1


@pytest.mark.parametrize(("told", "silent"), [("p1", "p10"), ("p10", "p1"), ("p1", "xp1")])
async def test_a_payment_id_that_contains_another_is_not_marked_by_it(ctx, staff, told, silent):
    from shop_bot.standalone import outbox

    port = jobs.make(ctx)
    await port.schedule(SCOPE, request(ctx, kind="stars_scan", payment=told))
    assert await port.run_due(gave_up(ctx, outbox.make(ctx))) == 0
    await port.schedule(SCOPE, request(ctx, kind="stars_scan", payment=silent))
    assert await port.run_due(gave_up(ctx, _Down())) == 0

    monitor = OperationalMonitor(ctx.db, staff.config)
    assert monitor.notify_owner() == 1
