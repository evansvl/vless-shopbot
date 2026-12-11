"""Standalone `SupportDesk` and the owner's side of support tickets (row 3.6a, spec 8.7).

Storage (migration `shop_0029`): `v5_support_tickets` per customer (`v5_accounts`),
`v5_support_messages` with the text or caption and the Telegram `file_id` (files are not
copied), `v5_support_counters` with the next ticket number of the bot. The old topics of the
support bot (`support_threads`) are another, optional channel and are not read here.

Customer side, the port: `open_or_append` takes the customer's row lock first, so two messages
of one customer at once are serialized and the second joins the ticket the first opened; the
partial unique index (one ticket not closed per customer) backs it. Ticket numbers come from
the counter row under its lock. A `request_key` seen before returns the first result. Limits:
10 messages an hour, 3 new tickets a day; `LimitReached` writes nothing.

Owner side, `SupportInbox`: the web panel (`/support`) lists tickets, shows a thread, answers
and closes. An answer goes to the customer through the outbox with «Ответить»
(`vless_shopbot_core.bot.support.answer_message`); the sender records `delivered_at` or
`delivery_error` on the message (`delivery_in`). An answer is refused (409) without a bot token,
while the outbox is paused because Telegram refuses the token, and on a closed ticket. Closing tells the
customer. The Telegram admin answers through the same `SupportInbox` once it moves to the
core (row 3.7).

Notifications: a new ticket or a new message of the customer queues an owner event in the same
transaction (`Outbox.to_owner`, the admin chat), at most once per 5 minutes per ticket
(`team_notified_at`). An answered ticket closes by itself 7 days after the delivered answer when
the customer did not write; it is closed lazily, when the customer writes or the panel lists.

There is no hand-over to the platform: that is a function of hosted vpn.supply (spec 8.7,
«standalone»), so these tables have no escalation columns.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    Uuid,
    and_,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert

from vless_shopbot_core.errors import Conflict, InvalidInput, LimitReached, NotFound
from vless_shopbot_core.models import TICKET_BODY_LIMIT, OwnerEvent, ShopScope, Ticket
from vless_shopbot_infrastructure.db import Account, Audit, Setting

from .context import StandaloneContext
from .jobs import check_scope, temporary_errors

if TYPE_CHECKING:
    import httpx
    from sqlalchemy.orm import Session

__all__ = [
    "AUTO_CLOSE",
    "MESSAGES_PER_HOUR",
    "NOTIFY_EVERY",
    "TICKETS_PER_DAY",
    "MessageView",
    "StandaloneSupportDesk",
    "SupportInbox",
    "TicketView",
    "delivery_in",
    "fetch_file",
    "inbox_for",
    "make",
    "merge_tickets_in",
]

MESSAGES_PER_HOUR = 10
TICKETS_PER_DAY = 3
NOTIFY_EVERY = timedelta(minutes=5)
AUTO_CLOSE = timedelta(days=7)
BOT_ID = "shop"
"""Counter key of the installation's single bot."""
PREVIEW = 300
"""Characters of a message shown in the owner's notification."""

# The tables of shop_0029. Their own metadata: the SQLite tests create `Base.metadata`, and these
# tables exist only after the migration on Postgres.
metadata = MetaData()
counters = Table(
    "v5_support_counters",
    metadata,
    Column("bot_id", String(64), primary_key=True),
    Column("next_ticket_seq", Integer, nullable=False),
)
tickets = Table(
    "v5_support_tickets",
    metadata,
    Column("id", Uuid(as_uuid=False), primary_key=True),
    Column("account_id", BigInteger, nullable=False),
    Column("seq", Integer, nullable=False),
    Column("status", String(16), nullable=False),
    Column("team_notified_at", DateTime(timezone=True)),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("last_message_at", DateTime(timezone=True), nullable=False),
    Column("closed_at", DateTime(timezone=True)),
)
messages = Table(
    "v5_support_messages",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("ticket_id", Uuid(as_uuid=False), nullable=False),
    Column("author", String(8), nullable=False),
    Column("author_name", String(200)),
    Column("body", Text),
    Column("tg_file_id", Text),
    Column("request_key", String(200)),
    Column("delivered_at", DateTime(timezone=True)),
    Column("delivery_error", String(100)),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

STATUS_LABELS = {"open": "Ждёт ответа", "answered": "Есть ответ", "closed": "Закрыто"}
SENT, BLOCKED, FAILED = "sent", "blocked", "failed"
"""Final states of an outbox message (`outbox`)."""


@dataclass(frozen=True)
class TicketView:
    """A ticket as the owner sees it in the list."""

    id: str
    seq: int
    status: str
    customer_id: str
    telegram_id: int | None
    username: str | None
    created_at: datetime
    last_message_at: datetime
    closed_at: datetime | None
    preview: str

    @property
    def status_label(self) -> str:
        return STATUS_LABELS[self.status]

    @property
    def customer_label(self) -> str:
        if self.username:
            return f"@{self.username}"
        return f"Telegram {self.telegram_id}" if self.telegram_id else f"ID {self.customer_id}"


@dataclass(frozen=True)
class MessageView:
    """One message of a thread."""

    id: int
    author: str
    author_name: str | None
    body: str | None
    has_file: bool
    created_at: datetime
    delivered_at: datetime | None
    delivery_error: str | None


def make(ctx: StandaloneContext) -> StandaloneSupportDesk:
    return StandaloneSupportDesk(ctx)


def inbox_for(runtime: Any) -> SupportInbox:
    """The owner's inbox of the running installation (`shop_bot.port.runtime.Runtime`)."""
    scope = ShopScope(shop_id=str(runtime.instance_id), bot_id=BOT_ID, bot_code="", tg_bot_id=0)
    return SupportInbox(StandaloneContext(db=runtime.db, scope=scope))


class StandaloneSupportDesk:
    """`SupportDesk` of the installation."""

    def __init__(self, ctx: StandaloneContext):
        self.ctx = ctx

    def __repr__(self) -> str:
        return "<StandaloneSupportDesk>"

    async def open_or_append(
        self,
        s: ShopScope,
        customer_id: str,
        text: str | None,
        file_id: str | None,
        request_key: str,
    ) -> Ticket:
        """Adds the message to the open ticket or opens one; limits of spec 8.7."""
        check_scope(self.ctx, s)
        account_id = _account_id(customer_id)
        body = text if text and text.strip() else None
        if body is None and not file_id:
            raise InvalidInput("Напишите сообщение или приложите файл.")
        if body is not None and len(body) > TICKET_BODY_LIMIT:
            raise InvalidInput(f"Сообщение длиннее {TICKET_BODY_LIMIT} символов.")
        with temporary_errors():
            return await self.ctx.run(
                self._open_or_append, account_id, body, file_id or None, request_key
            )

    async def tickets(self, s: ShopScope, customer_id: str) -> list[Ticket]:
        """Tickets of the customer, newest first."""
        check_scope(self.ctx, s)
        account_id = _account_id(customer_id)
        with temporary_errors():
            return await self.ctx.run(self._tickets, account_id)

    # Work in a worker thread

    def _open_or_append(
        self, account_id: int, body: str | None, file_id: str | None, request_key: str
    ) -> Ticket:
        with self.ctx.transaction() as session:
            # The customer's row lock serializes their messages: two at once make one ticket.
            account = session.execute(
                select(Account.id, Account.telegram_id, Account.telegram_username)
                .where(Account.id == account_id)
                .with_for_update()
            ).first()
            if account is None:
                raise NotFound("Пользователь не найден.")
            repeated = _by_request_key(session, account_id, request_key)
            if repeated is not None:
                return repeated
            now = self.ctx.clock.now()
            close_expired_in(session, now, account_id)
            _check_hourly(session, account_id, now)
            current = session.execute(
                select(tickets)
                .where(tickets.c.account_id == account_id, tickets.c.status != "closed")
                .with_for_update()
            ).first()
            if current is None:
                _check_daily(session, account_id, now)
                ticket_id, seq = str(uuid4()), _next_seq(session)
                session.execute(
                    tickets.insert().values(
                        id=ticket_id,
                        account_id=account_id,
                        seq=seq,
                        status="open",
                        created_at=now,
                        last_message_at=now,
                    )
                )
                notified, kind = None, "support_ticket"
            else:
                ticket_id, seq = current.id, current.seq
                session.execute(
                    update(tickets)
                    .where(tickets.c.id == ticket_id)
                    .values(status="open", last_message_at=now)
                )
                notified, kind = current.team_notified_at, "support_message"
            message_id = session.execute(
                messages.insert()
                .values(
                    ticket_id=ticket_id,
                    author="user",
                    body=body,
                    tg_file_id=file_id,
                    request_key=request_key,
                    created_at=now,
                )
                .returning(messages.c.id)
            ).scalar_one()
            if notified is None or now - notified >= NOTIFY_EVERY:
                event = OwnerEvent(
                    kind=kind,
                    subject_id=ticket_id,
                    details=(
                        ("Обращение", f"#{seq}"),
                        ("Пользователь", _who(account.telegram_username, account.telegram_id)),
                        ("Сообщение", _preview(body, file_id)),
                    ),
                )
                self._outbox().queue_owner_in(event, f"support:notify:{message_id}")
                session.execute(
                    update(tickets).where(tickets.c.id == ticket_id).values(team_notified_at=now)
                )
            return Ticket(
                id=ticket_id,
                seq=seq,
                status="open",
                created_at=current.created_at if current is not None else now,
                last_message_at=now,
                just_opened=current is None,
            )

    def _tickets(self, account_id: int) -> list[Ticket]:
        with self.ctx.transaction() as session:
            if session.get(Account, account_id) is None:
                raise NotFound("Пользователь не найден.")
            close_expired_in(session, self.ctx.clock.now(), account_id)
            rows = session.execute(
                select(tickets)
                .where(tickets.c.account_id == account_id)
                .order_by(tickets.c.created_at.desc(), tickets.c.seq.desc())
            ).all()
            return [_ticket(row) for row in rows]

    def _outbox(self) -> Any:
        from .outbox import StandaloneOutbox

        port = self.ctx.ports.get("outbox")
        return port if isinstance(port, StandaloneOutbox) else StandaloneOutbox(self.ctx)


class SupportInbox:
    """The owner's side: list, thread, answer and close (web panel; Telegram admin in row 3.7).

    Synchronous: the web panel is Flask. `actor` names who answered or closed, as the panel's
    other journals do.
    """

    def __init__(self, ctx: StandaloneContext):
        self.ctx = ctx

    def list(self, status: str | None = None, limit: int = 100) -> list[TicketView]:
        """Tickets of a status (all without one), latest message first."""
        if status is not None and status not in STATUS_LABELS:
            raise InvalidInput("Неизвестное состояние обращения.")
        with temporary_errors(), self.ctx.transaction() as session:
            close_expired_in(session, self.ctx.clock.now())
            last = (
                select(messages.c.ticket_id, func.max(messages.c.id).label("last_id"))
                .group_by(messages.c.ticket_id)
                .subquery()
            )
            query = (
                select(
                    tickets,
                    Account.telegram_id,
                    Account.telegram_username,
                    messages.c.body,
                    messages.c.tg_file_id,
                )
                .join(Account, Account.id == tickets.c.account_id)
                .join(last, last.c.ticket_id == tickets.c.id)
                .join(messages, messages.c.id == last.c.last_id)
                .order_by(tickets.c.last_message_at.desc(), tickets.c.seq.desc())
                .limit(max(1, min(limit, 500)))
            )
            if status is not None:
                query = query.where(tickets.c.status == status)
            return [_ticket_view(row) for row in session.execute(query).all()]

    def counts(self) -> dict[str, int]:
        """Tickets per status."""
        with temporary_errors(), self.ctx.transaction() as session:
            rows = session.execute(
                select(tickets.c.status, func.count()).group_by(tickets.c.status)
            ).all()
        found = {status: 0 for status in STATUS_LABELS}
        found.update({status: count for status, count in rows})
        return found

    def thread(self, ticket_id: str) -> tuple[TicketView, list[MessageView]]:
        """The ticket and its messages, oldest first; `NotFound` for an unknown id."""
        _uuid(ticket_id)
        with temporary_errors(), self.ctx.transaction() as session:
            close_expired_in(session, self.ctx.clock.now())
            row = session.execute(
                select(tickets, Account.telegram_id, Account.telegram_username)
                .join(Account, Account.id == tickets.c.account_id)
                .where(tickets.c.id == ticket_id)
            ).first()
            if row is None:
                raise NotFound("Обращение не найдено.")
            found = session.execute(
                select(messages)
                .where(messages.c.ticket_id == ticket_id)
                .order_by(messages.c.created_at, messages.c.id)
            ).all()
        thread = [
            MessageView(
                id=m.id,
                author=m.author,
                author_name=m.author_name,
                body=m.body,
                has_file=m.tg_file_id is not None,
                created_at=m.created_at,
                delivered_at=m.delivered_at,
                delivery_error=m.delivery_error,
            )
            for m in found
        ]
        first = found[0] if found else None
        view = _ticket_view(
            row,
            body=first.body if first else None,
            file_id=first.tg_file_id if first else None,
        )
        return view, thread

    def file_id(self, ticket_id: str, message_id: int) -> str:
        """The Telegram `file_id` of a customer's attachment in this ticket."""
        _uuid(ticket_id)
        with temporary_errors(), self.ctx.transaction() as session:
            found = session.scalar(
                select(messages.c.tg_file_id).where(
                    messages.c.id == message_id, messages.c.ticket_id == ticket_id
                )
            )
        if not found:
            raise NotFound("Файл не найден.")
        return found

    def reply(
        self, ticket_id: str, body: str, actor: str, request_key: str | None = None
    ) -> MessageView:
        """Answers the customer: the ticket becomes answered, the message goes through the outbox.

        With `request_key` (the Telegram admin passes `ctx.request_key("ticket_reply")`), a team
        message of this ticket with that key, found under the ticket's row lock, is returned
        as it is: a repeated update answers the customer once (row 3.7).
        """
        from vless_shopbot_core.bot.support import answer_message

        _uuid(ticket_id)
        text = (body or "").strip()
        if not text:
            raise InvalidInput("Напишите ответ.")
        if len(text) > TICKET_BODY_LIMIT:
            raise InvalidInput(f"Ответ длиннее {TICKET_BODY_LIMIT} символов.")
        with temporary_errors(), self.ctx.transaction() as session:
            now = self.ctx.clock.now()
            ticket = self._locked(session, ticket_id)
            if request_key is not None:
                first = session.execute(
                    select(messages).where(
                        messages.c.ticket_id == ticket_id,
                        messages.c.author == "team",
                        messages.c.request_key == request_key,
                    )
                ).first()
                if first is not None:
                    return MessageView(
                        first.id,
                        "team",
                        first.author_name,
                        first.body,
                        False,
                        first.created_at,
                        first.delivered_at,
                        first.delivery_error,
                    )
            if ticket.status == "closed":
                raise Conflict("Обращение закрыто, ответить в него нельзя.", "ticket_closed")
            if _sending_paused(session) or not self._has_token():
                raise Conflict(
                    "Бот сейчас не отправляет сообщения: токен бота не указан или Telegram его "
                    "не принимает. Укажите верный токен в настройках и ответьте снова.",
                    "bot_not_working",
                )
            message_id = session.execute(
                messages.insert()
                .values(
                    ticket_id=ticket_id,
                    author="team",
                    author_name=actor[:200] or None,
                    body=text,
                    request_key=request_key,
                    created_at=now,
                )
                .returning(messages.c.id)
            ).scalar_one()
            session.execute(
                update(tickets)
                .where(tickets.c.id == ticket_id)
                .values(status="answered", last_message_at=now)
            )
            self._outbox().queue_customer_in(
                str(ticket.account_id),
                answer_message(self._texts(), ticket.seq, text),
                f"support:reply:{message_id}",
                support_message_id=message_id,
            )
            session.add(
                Audit(
                    action="support_ticket_answered",
                    target=ticket_id,
                    reason=f"Ответ по обращению #{ticket.seq}.",
                    details={"actor": actor, "message_id": message_id},
                )
            )
        return MessageView(message_id, "team", actor or None, text, False, now, None, None)

    def close(self, ticket_id: str, actor: str) -> bool:
        """Closes the ticket and tells the customer; False when it was closed already."""
        from vless_shopbot_core.bot.support import closed_message

        _uuid(ticket_id)
        with temporary_errors(), self.ctx.transaction() as session:
            ticket = self._locked(session, ticket_id)
            if ticket.status == "closed":
                return False
            session.execute(
                update(tickets)
                .where(tickets.c.id == ticket_id)
                .values(status="closed", closed_at=self.ctx.clock.now())
            )
            self._outbox().queue_customer_in(
                str(ticket.account_id),
                closed_message(self._texts(), ticket.seq),
                f"support:closed:{ticket_id}",
            )
            session.add(
                Audit(
                    action="support_ticket_closed",
                    target=ticket_id,
                    reason=f"Обращение #{ticket.seq} закрыто.",
                    details={"actor": actor},
                )
            )
        return True

    def download(
        self, ticket_id: str, message_id: int, transport: httpx.BaseTransport | None = None
    ) -> tuple[bytes, str]:
        """The attachment's bytes and file name, through the Bot API of the shop's bot."""
        file_id = self.file_id(ticket_id, message_id)
        token = self._token()
        if not token:
            raise Conflict("Токен бота не указан: файл взять неоткуда.", "bot_not_working")
        return fetch_file(token, file_id, transport)

    # Helpers

    def _token(self) -> str | None:
        """The bot token of the installation (env wins over the stored setting)."""
        from .settings import stored_install_settings

        token = stored_install_settings(self.ctx).telegram.token
        secret = token.get_secret_value() if hasattr(token, "get_secret_value") else token
        return str(secret) if secret else None

    def _has_token(self) -> bool:
        return self._token() is not None

    @staticmethod
    def _locked(session: Session, ticket_id: str) -> Any:
        row = session.execute(
            select(tickets).where(tickets.c.id == ticket_id).with_for_update()
        ).first()
        if row is None:
            raise NotFound("Обращение не найдено.")
        return row

    def _texts(self) -> Any:
        """The bot's texts with the owner's overrides, read in the open transaction."""
        from vless_shopbot_core.middleware import Texts

        from .settings import stored_shop_settings

        settings = stored_shop_settings(self.ctx.db)
        return Texts(settings.texts.overrides, {"brand": settings.brand.name})

    def _outbox(self) -> Any:
        from .outbox import StandaloneOutbox

        return StandaloneOutbox(self.ctx)


# Shared helpers


def close_expired_in(session: Session, now: datetime, account_id: int | None = None) -> int:
    """Closes answered tickets 7 days after the answer was delivered and the customer was silent.

    An answered ticket has no customer message after the team's last answer (one turns it back to
    open), so the clock runs from `delivered_at` of that answer; an undelivered one keeps it open.
    """
    other = messages.alias("other")
    last = (
        select(func.max(other.c.id))
        .where(other.c.ticket_id == tickets.c.id)
        .correlate(tickets)
        .scalar_subquery()
    )
    delivered = (
        select(messages.c.delivered_at)
        .where(messages.c.id == last, messages.c.author == "team")
        .correlate(tickets)
        .scalar_subquery()
    )
    condition = and_(tickets.c.status == "answered", delivered <= now - AUTO_CLOSE)
    if account_id is not None:
        condition = and_(condition, tickets.c.account_id == account_id)
    result = session.execute(
        update(tickets).where(condition).values(status="closed", closed_at=delivered + AUTO_CLOSE)
    )
    return result.rowcount or 0


FILE_LIMIT = 20 * 1024 * 1024
"""The Bot API gives bots files up to 20 MB."""


def fetch_file(
    token: str, file_id: str, transport: httpx.BaseTransport | None = None
) -> tuple[bytes, str]:
    """`getFile`, then the file itself; Telegram refusing is `Conflict`. The token is never logged."""
    import httpx

    refused = Conflict("Telegram не отдал файл. Попробуйте позже.", "file_unavailable")
    base = f"https://api.telegram.org/bot{token}"
    try:
        with httpx.Client(transport=transport, timeout=20) as client:
            answer = client.get(f"{base}/getFile", params={"file_id": file_id})
            path = answer.json().get("result", {}).get("file_path") if answer.is_success else None
            if not isinstance(path, str) or not path:
                raise refused
            response = client.get(f"https://api.telegram.org/file/bot{token}/{path}")
    except (httpx.HTTPError, ValueError):
        raise refused from None
    if not response.is_success or len(response.content) > FILE_LIMIT:
        raise refused
    return response.content, path.rsplit("/", 1)[-1]


def delivery_in(
    session: Session, message_id: int, state: str, error: str | None, at: datetime
) -> None:
    """Records what the outbox did with a team answer: sent, or blocked and failed with why."""
    values: dict[str, Any]
    if state == SENT:
        values = {"delivered_at": at, "delivery_error": None}
    elif state in (BLOCKED, FAILED):
        values = {"delivered_at": None, "delivery_error": (error or state)[:100]}
    else:
        return
    session.execute(
        update(messages)
        .where(messages.c.id == message_id, messages.c.author == "team")
        .values(**values)
    )


def merge_tickets_in(session: Session, target_id: int, source_id: int, now: datetime) -> None:
    """Tickets of `source` move to `target` in an account merge (`Accounts.confirm_telegram_link`).

    One ticket in work per customer stays: when both have one, the newer one's messages move
    into the older one, which takes the latest activity (open if either waits for the team), and
    the emptied newer ticket is closed, keeping its number. Called inside the merge transaction.
    """
    rows = session.execute(
        select(tickets)
        .where(tickets.c.account_id.in_([target_id, source_id]), tickets.c.status != "closed")
        .order_by(tickets.c.created_at, tickets.c.seq)
        .with_for_update()
    ).all()
    if len(rows) == 2:
        older, newer = rows
        session.execute(
            update(messages).where(messages.c.ticket_id == newer.id).values(ticket_id=older.id)
        )
        notified = [at for at in (older.team_notified_at, newer.team_notified_at) if at]
        session.execute(
            update(tickets).where(tickets.c.id == newer.id).values(status="closed", closed_at=now)
        )
        session.execute(
            update(tickets)
            .where(tickets.c.id == older.id)
            .values(
                status="open" if "open" in (older.status, newer.status) else "answered",
                last_message_at=max(older.last_message_at, newer.last_message_at),
                team_notified_at=max(notified) if notified else None,
            )
        )
    session.execute(
        update(tickets).where(tickets.c.account_id == source_id).values(account_id=target_id)
    )


def _by_request_key(session: Session, account_id: int, request_key: str) -> Ticket | None:
    """The first result of a repeated update: the ticket its message went to."""
    found = session.execute(
        select(messages.c.id.label("message_id"), tickets)
        .join(tickets, tickets.c.id == messages.c.ticket_id)
        .where(messages.c.request_key == request_key, tickets.c.account_id == account_id)
    ).first()
    if found is None:
        return None
    first = session.scalar(select(func.min(messages.c.id)).where(messages.c.ticket_id == found.id))
    return Ticket(
        id=str(found.id),
        seq=found.seq,
        status=found.status,
        created_at=found.created_at,
        last_message_at=found.last_message_at,
        just_opened=first == found.message_id,
    )


def _check_hourly(session: Session, account_id: int, now: datetime) -> None:
    recent = session.scalars(
        select(messages.c.created_at)
        .join(tickets, tickets.c.id == messages.c.ticket_id)
        .where(
            tickets.c.account_id == account_id,
            messages.c.author == "user",
            messages.c.created_at > now - timedelta(hours=1),
        )
        .order_by(messages.c.created_at.desc())
        .limit(MESSAGES_PER_HOUR)
    ).all()
    if len(recent) >= MESSAGES_PER_HOUR:
        raise LimitReached(
            "Сообщений слишком много. Подождите немного и напишите снова.",
            "support_messages_limit",
            retry_at=recent[-1] + timedelta(hours=1),
        )


def _check_daily(session: Session, account_id: int, now: datetime) -> None:
    opened = session.scalars(
        select(tickets.c.created_at)
        .where(tickets.c.account_id == account_id, tickets.c.created_at > now - timedelta(days=1))
        .order_by(tickets.c.created_at.desc())
        .limit(TICKETS_PER_DAY)
    ).all()
    if len(opened) >= TICKETS_PER_DAY:
        raise LimitReached(
            "Сегодня открыто много обращений. Подождите немного и напишите снова.",
            "support_tickets_limit",
            retry_at=opened[-1] + timedelta(days=1),
        )


def _next_seq(session: Session) -> int:
    """The next ticket number of the bot under the counter's row lock."""
    statement = insert(counters).values(bot_id=BOT_ID, next_ticket_seq=2)
    statement = statement.on_conflict_do_update(
        index_elements=[counters.c.bot_id],
        set_={"next_ticket_seq": counters.c.next_ticket_seq + 1},
    ).returning(counters.c.next_ticket_seq)
    return session.execute(statement).scalar_one() - 1


def _sending_paused(session: Session) -> bool:
    from .outbox import PAUSE_KEY

    return session.get(Setting, PAUSE_KEY) is not None


def _ticket(row: Any) -> Ticket:
    return Ticket(
        id=str(row.id),
        seq=row.seq,
        status=row.status,
        created_at=row.created_at,
        last_message_at=row.last_message_at,
    )


def _ticket_view(row: Any, *, body: str | None = None, file_id: str | None = None) -> TicketView:
    mapping = row._mapping
    body = mapping.get("body", body)
    file_id = mapping.get("tg_file_id", file_id)
    return TicketView(
        id=str(row.id),
        seq=row.seq,
        status=row.status,
        customer_id=str(row.account_id),
        telegram_id=row.telegram_id,
        username=row.telegram_username,
        created_at=row.created_at,
        last_message_at=row.last_message_at,
        closed_at=row.closed_at,
        preview=_preview(body, file_id),
    )


def _preview(body: str | None, file_id: str | None) -> str:
    if body:
        text = " ".join(body.split())
        return text if len(text) <= PREVIEW else text[: PREVIEW - 1] + "…"
    return "Фото или файл" if file_id else ""


def _who(username: str | None, telegram_id: int | None) -> str:
    if username:
        return f"@{username} ({telegram_id})"
    return str(telegram_id) if telegram_id is not None else "без Telegram"


def _account_id(customer_id: str) -> int:
    if not customer_id.isdigit() or len(customer_id) > 18:
        raise NotFound("Пользователь не найден.")
    return int(customer_id)


def _uuid(value: str) -> None:
    try:
        UUID(value)
    except (TypeError, ValueError):
        raise NotFound("Обращение не найдено.") from None
