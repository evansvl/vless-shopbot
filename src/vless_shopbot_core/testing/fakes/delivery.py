"""Fake outbox, jobs and support desk."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from ...errors import InvalidInput, LimitReached
from ...models import TICKET_BODY_LIMIT, JobRequest, Outgoing, OwnerEvent, ShopScope, Ticket
from .state import Base, Sent, TicketRow

MESSAGES_PER_HOUR = 10
TICKETS_PER_DAY = 3


class DeliveryPorts(Base):
    # Outbox

    async def to_customer(
        self, s: ShopScope, customer_id: str, message: Outgoing, request_key: str
    ) -> None:
        """Queues a message to the customer once per request_key (plan 3.3, spec 8.2)."""
        shop = self._shop(s, "to_customer")
        self._customer(shop, customer_id)
        self._once(
            shop,
            "to_customer",
            request_key,
            lambda: shop.sent.append(Sent(customer_id, request_key, message.text)),
        )

    async def to_owner(self, s: ShopScope, event: OwnerEvent, request_key: str) -> None:
        """Queues an owner event once per request_key (spec 2.6)."""
        shop = self._shop(s, "to_owner")
        self._once(
            shop,
            "to_owner",
            request_key,
            lambda: shop.sent.append(Sent("owner", request_key, event.kind)),
        )

    # Jobs

    async def schedule(self, s: ShopScope, job: JobRequest) -> None:
        """The same job twice is one job; the payment is not looked up, as in standalone: a kept
        fact of a payment the shop cannot find is the one record of the charge (spec 4.5)."""
        shop = self._shop(s, "schedule")
        if job.fact is not None and any(_same_fact(job, kept) for kept in shop.jobs):
            return
        if job not in shop.jobs:
            shop.jobs.append(job)

    # SupportDesk

    async def open_or_append(
        self,
        s: ShopScope,
        customer_id: str,
        text: str | None,
        file_id: str | None,
        request_key: str,
    ) -> Ticket:
        """Appends to the open ticket or opens one; limits of spec 8.7."""
        shop = self._shop(s, "open_or_append")

        def make() -> Ticket:
            self._customer(shop, customer_id)
            if not (text and text.strip()) and not file_id:
                raise InvalidInput("Напишите сообщение или приложите файл.")
            if text is not None and len(text) > TICKET_BODY_LIMIT:
                raise InvalidInput(f"Сообщение длиннее {TICKET_BODY_LIMIT} символов.")
            own = [row for row in shop.tickets.values() if row.customer_id == customer_id]
            hour_ago = self._now - timedelta(hours=1)
            recent = sorted(at for row in own for at in row.messages if at > hour_ago)
            if len(recent) >= MESSAGES_PER_HOUR:
                raise LimitReached(retry_at=recent[0] + timedelta(hours=1))
            open_row = next((r for r in own if r.ticket.status != "closed"), None)
            if open_row is not None:
                open_row.messages.append(self._now)
                open_row.ticket = replace(
                    open_row.ticket, status="open", last_message_at=self._now, just_opened=False
                )
                return open_row.ticket
            day_ago = self._now - timedelta(days=1)
            opened = sorted(r.ticket.created_at for r in own if r.ticket.created_at > day_ago)
            if len(opened) >= TICKETS_PER_DAY:
                raise LimitReached(retry_at=opened[0] + timedelta(days=1))
            ticket = Ticket(
                id=self._id("ticket"),
                seq=shop.next_ticket_seq,
                status="open",
                created_at=self._now,
                last_message_at=self._now,
                just_opened=True,
            )
            shop.next_ticket_seq += 1
            shop.tickets[ticket.id] = TicketRow(customer_id, ticket, [self._now])
            return ticket

        return self._once(shop, "open_or_append", request_key, make)

    async def tickets(self, s: ShopScope, customer_id: str) -> list[Ticket]:
        """Tickets of the customer, newest first (spec 8.7)."""
        shop = self._shop(s, "tickets")
        self._customer(shop, customer_id)
        own = [row.ticket for row in shop.tickets.values() if row.customer_id == customer_id]
        ordered = sorted(own, key=lambda t: (t.created_at, t.seq), reverse=True)
        return [replace(ticket, just_opened=False) for ticket in ordered]


def _same_fact(job: JobRequest, kept: JobRequest) -> bool:
    """A kept fact is one job per kind, payment and Telegram charge, whatever its time."""
    return kept.fact is not None and (kept.kind, kept.payment_id, kept.fact.tg_charge_id) == (
        job.kind,
        job.payment_id,
        job.fact.tg_charge_id,
    )
