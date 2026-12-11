"""Contracts of Outbox, Jobs, SupportDesk and OperationsQueue."""

from __future__ import annotations

from datetime import timedelta

from ...errors import DomainError, InvalidInput, LimitReached, NotFound, TemporaryFailure
from ...models import TICKET_BODY_LIMIT, JobRequest, Outgoing, OwnerEvent, PaymentFact
from ...operations import OperationFilter, OperationRecord, Resolution
from ._support import NotApplicable, contract, customer, key, new_quote, open_payment, raises
from .harness import Harness, Sent

MESSAGE = Outgoing(text="Подписка «Example VPN» готова.")
EVENT = OwnerEvent(kind="support_ticket", subject_id="ticket-example")

# Outbox


@contract("Outbox")
async def to_customer_delivers_once_per_key(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    request_key = key(s)
    await b.outbox.to_customer(s, c.id, MESSAGE, request_key)
    await b.outbox.to_customer(s, c.id, MESSAGE, request_key)
    assert await h.sent(s) == [Sent(c.id, request_key, MESSAGE.text)]
    assert await h.sent(other) == []


@contract("Outbox")
async def one_key_serves_customer_and_owner(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    request_key = key(s)
    await b.outbox.to_customer(s, c.id, MESSAGE, request_key)
    await b.outbox.to_owner(s, EVENT, request_key)
    await b.outbox.to_owner(s, EVENT, request_key)
    sent = await h.sent(s)
    assert sorted(m.to for m in sent) == sorted([c.id, "owner"]), sent


@contract("Outbox")
async def temporary_failure_loses_nothing(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    request_key = key(s)
    await h.fail_next(s, "to_customer")
    with raises(TemporaryFailure):
        await b.outbox.to_customer(s, c.id, MESSAGE, request_key)
    assert await h.sent(s) == []
    await b.outbox.to_customer(s, c.id, MESSAGE, request_key)
    assert len(await h.sent(s)) == 1


@contract("Outbox")
async def foreign_customer_gets_nothing(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    c = await customer(h, s)
    with raises(NotFound):
        await h.backends(other).outbox.to_customer(other, c.id, MESSAGE, key(other))
    assert await h.sent(other) == [] and await h.sent(s) == []


# Jobs


@contract("Jobs")
async def schedule_is_idempotent(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    job = JobRequest(kind="stars_scan", payment_id=payment.id, run_at=b.clock.now())
    before = (await h.jobs(s)).count(job)
    await b.jobs.schedule(s, job)
    await b.jobs.schedule(s, job)
    assert (await h.jobs(s)).count(job) == max(before, 1)


@contract("Jobs")
async def a_kept_fact_and_its_payer_survive_one_job_per_charge(h: Harness) -> None:
    """A job with `fact` is the only record of a Telegram charge (spec 4.5): kept whole, one
    job per kind, payment and charge whatever its time, also for a payment the shop lost."""
    s = await h.new_shop()
    b = h.backends(s)
    now = b.clock.now()
    for payment_id in ("pay-kept-example", "payment-the-shop-does-not-know"):

        def kept(charge: str, kind: str = "stars_scan", later: int = 0) -> JobRequest:
            fact = PaymentFact(
                source="stars",
                paid_at=now - timedelta(seconds=7),
                amount_stars=50,
                tg_charge_id=charge,
            )
            return JobRequest(
                kind=kind,
                payment_id=payment_id,
                run_at=now + timedelta(minutes=later),
                fact=fact,
                payer=500_000_001,
            )

        first = kept("stxExampleA")
        for job in (first, kept("stxExampleA", later=5), kept("stxExampleB")):
            await b.jobs.schedule(s, job)
        await b.jobs.schedule(s, kept("stxExampleA", kind="stars_refund"))
        mine = [job for job in await h.jobs(s) if job.payment_id == payment_id]
        assert first in mine, "the fact and the payer come back as they were scheduled"
        assert sorted((job.kind, job.fact.tg_charge_id) for job in mine if job.fact) == [
            ("stars_refund", "stxExampleA"),
            ("stars_scan", "stxExampleA"),
            ("stars_scan", "stxExampleB"),
        ]
        assert all(job.payer == 500_000_001 for job in mine)


# SupportDesk


@contract("SupportDesk")
async def first_message_opens_a_ticket_then_appends(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    opened = await b.support_desk.open_or_append(s, c.id, "Не подключается", None, key(s))
    assert opened.just_opened and opened.status == "open" and opened.seq >= 1
    added = await b.support_desk.open_or_append(s, c.id, None, "example-file-id", key(s))
    assert added.id == opened.id and not added.just_opened
    tickets = await b.support_desk.tickets(s, c.id)
    assert [t.id for t in tickets] == [opened.id]


@contract("SupportDesk")
async def repeat_by_key_returns_the_first_result(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    request_key = key(s)
    first = await b.support_desk.open_or_append(s, c.id, "Вопрос", None, request_key)
    again = await b.support_desk.open_or_append(s, c.id, "Вопрос", None, request_key)
    assert again.id == first.id and again.just_opened


@contract("SupportDesk")
async def messages_are_limited_per_hour(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    for number in range(10):
        await b.support_desk.open_or_append(s, c.id, f"Сообщение {number}", None, key(s))
    with raises(LimitReached) as caught:
        await b.support_desk.open_or_append(s, c.id, "Ещё одно", None, key(s))
    error = caught.value
    assert isinstance(error, LimitReached)
    assert error.retry_at is None or error.retry_at > b.clock.now()
    await h.advance(timedelta(hours=1, minutes=1))
    await b.support_desk.open_or_append(s, c.id, "Через час", None, key(s))


@contract("SupportDesk")
async def new_tickets_are_limited_per_day(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    for number in range(3):
        ticket = await b.support_desk.open_or_append(s, c.id, f"Вопрос {number}", None, key(s))
        assert ticket.just_opened, "a message after closing opens a new ticket"
        await h.close_ticket(s, ticket.id)
    with raises(LimitReached) as caught:
        await b.support_desk.open_or_append(s, c.id, "Четвёртый вопрос", None, key(s))
    error = caught.value
    assert isinstance(error, LimitReached)
    assert error.retry_at is None or error.retry_at > b.clock.now()
    assert len(await b.support_desk.tickets(s, c.id)) == 3
    await h.advance(timedelta(days=1, minutes=1))
    fourth = await b.support_desk.open_or_append(s, c.id, "Через сутки", None, key(s))
    assert fourth.just_opened and len(await b.support_desk.tickets(s, c.id)) == 4


@contract("SupportDesk")
async def empty_message_is_invalid(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    with raises(InvalidInput):
        await b.support_desk.open_or_append(s, c.id, None, None, key(s))
    assert await b.support_desk.tickets(s, c.id) == []


@contract("SupportDesk")
async def too_long_message_is_invalid(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    with raises(InvalidInput):
        await b.support_desk.open_or_append(s, c.id, "x" * (TICKET_BODY_LIMIT + 1), None, key(s))
    assert await b.support_desk.tickets(s, c.id) == []
    longest = await b.support_desk.open_or_append(s, c.id, "x" * TICKET_BODY_LIMIT, None, key(s))
    assert longest.just_opened


@contract("SupportDesk")
async def a_message_after_the_answer_reopens_the_ticket(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    opened = await b.support_desk.open_or_append(s, c.id, "Не подключается", None, key(s))
    await h.answer_ticket(s, opened.id, "Обновите подписку в приложении.")
    assert [t.status for t in await b.support_desk.tickets(s, c.id)] == ["answered"]
    again = await b.support_desk.open_or_append(s, c.id, "Не помогло", None, key(s))
    assert again.id == opened.id and again.status == "open" and not again.just_opened


@contract("SupportDesk")
async def numbers_grow_across_customers_of_the_shop(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    first, second = await customer(h, s), await customer(h, s)
    one = await b.support_desk.open_or_append(s, first.id, "Вопрос", None, key(s))
    two = await b.support_desk.open_or_append(s, second.id, "Вопрос", None, key(s))
    await h.close_ticket(s, one.id)
    three = await b.support_desk.open_or_append(s, first.id, "Ещё вопрос", None, key(s))
    assert one.seq < two.seq < three.seq


@contract("SupportDesk")
async def tickets_belong_to_their_customer_and_shop(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    b, ob = h.backends(s), h.backends(other)
    owner, neighbour = await customer(h, s), await customer(h, s)
    twin = await customer(h, other, owner.tg_user_id)
    mine = await b.support_desk.open_or_append(s, owner.id, "Вопрос", None, key(s))
    theirs = await ob.support_desk.open_or_append(other, twin.id, "Вопрос", None, key(other))
    assert theirs.id != mine.id and theirs.just_opened
    assert await b.support_desk.tickets(s, neighbour.id) == []
    assert [t.id for t in await ob.support_desk.tickets(other, twin.id)] == [theirs.id]
    with raises(NotFound):
        await ob.support_desk.tickets(other, owner.id)


# OperationsQueue


def _record(number: int, at) -> OperationRecord:
    return OperationRecord(
        kind="job",
        id=f"job-example-{number}",
        state="failed",
        created_at=at,
        token=f"v{number}",
        can_resolve=True,
    )


@contract("OperationsQueue")
async def resolve_closes_a_record_once(h: Harness) -> None:
    s = await h.new_shop()
    queue = h.operations(s)
    if queue is None:
        raise NotApplicable("no operations queue")
    now = h.backends(s).clock.now()
    record = _record(1, now)
    await h.add_operation(s, record)
    page = queue.list(OperationFilter(kinds=("job",)))
    assert record.id in [r.id for r in page.records] and page.counts.get("job", 0) >= 1
    stale = Resolution(kind="job", id=record.id, token="v0", actor="owner")
    with raises(DomainError) as caught:
        queue.resolve(stale)
    assert getattr(caught.value, "code", None) == "operation_review_stale"
    assert record.id in [r.id for r in queue.list(OperationFilter()).records]
    entry = queue.resolve(Resolution(kind="job", id=record.id, token="v1", actor="owner"))
    assert (entry.kind, entry.id) == ("job", record.id)
    assert record.id not in [r.id for r in queue.list(OperationFilter()).records]
    with raises(DomainError):
        queue.resolve(Resolution(kind="job", id=record.id, token="v1", actor="owner"))
    assert queue.get("job", "job-example-missing") is None


@contract("OperationsQueue")
async def queues_are_per_shop(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    queue, other_queue = h.operations(s), h.operations(other)
    if queue is None or other_queue is None:
        raise NotApplicable("no operations queue")
    await h.add_operation(s, _record(2, h.backends(s).clock.now()))
    assert queue.list(OperationFilter()).records
    assert not other_queue.list(OperationFilter()).records
    assert other_queue.get("job", "job-example-2") is None
