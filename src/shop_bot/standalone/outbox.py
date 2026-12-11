"""Standalone `Outbox`: messages outside a reply, queued in the database (plan 3.3 row 2.4).

`to_customer` and `to_owner` only queue: one row of the existing `v5_jobs` table per message,
kind `outbox_message`, keyed by recipient and `request_key`, so a repeat with the same key is
one message, and a temporary failure before the commit leaves nothing half-written. The rows
use their own states (`queued`, `sending`, `sent`, `blocked`, `failed`), never `pending`, which
the generic fallback of `Commerce.run_jobs` would take over, and they stay out of
`NotificationService`: its deliveries escape HTML and add a title, while `Outgoing` is ready
Telegram HTML with inline buttons.

`StandaloneOutbox.deliver_due` is the sender the runtime calls in its loop, like
`NotificationService.deliver_pending`. It claims due rows with a lease and sends them through
`ctx.bot`; a sender that dies mid-send leaves the row to be claimed again after the lease, so a
message may arrive twice and is never lost. Telegram answers:

- 429 waits `retry_after`; a missing admin ID makes an owner event wait. Waits are not attempts.
- 5xx and network errors retry with a growing delay; after `GIVE_UP_AFTER` the message fails.
- 401 pauses all sending of this bot token; the pause is a record of the operations queue, and
  no message is used up by it. It lifts when the bot runs with another token, when `getMe`
  answers (first round of a process, then every `PROBE_INTERVAL`), or when the owner marks the
  record «Решено»; a new 401 then pauses again with the record back in the queue.
- 403 blocks the message. For a customer it sets `telegram_notifications_blocked`, guarded by
  the `telegram-activity:<account>` generation as the legacy notifications do: a fresh message
  from the customer in between (`NotificationService.resume_telegram`) wins.
- Every message that fails, and an owner event the owner's chat refused, is a `delivery` record
  of the operations queue, so a lost payment link is visible to the owner.
- An owner event older than `OWNER_EVENT_TTL` when claimed is `expired` and not sent: one log
  line per row and one `delivery` record per day with counts by kind (row 3.7). Customer messages
  never expire: every customer kind today stays true when late.

Owner events go to the owner of the running process (`OWNER_KEY`) while that ID is still in
`install.telegram.admin_ids`, otherwise to the first ID of the list (row 3.7, L5).
"""

from __future__ import annotations

import html
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from vless_shopbot_core.errors import NotFound, TemporaryFailure
from vless_shopbot_core.models import Button, Outgoing, OwnerEvent, ShopScope
from vless_shopbot_core.operations import OperationRecord
from vless_shopbot_infrastructure.db import Account, Job, Setting

from .context import StandaloneContext
from .jobs import (
    GIVE_UP_AFTER,
    backoff,
    check_scope,
    close_operation,
    digest,
    put_operation,
    stored_record,
    temporary_errors,
    utc,
)

if TYPE_CHECKING:
    from aiogram import Bot
    from sqlalchemy.orm import Session

__all__ = ["ACCEPTED", "KIND", "StandaloneOutbox", "make", "owner_text"]

log = logging.getLogger(__name__)

KIND = "outbox_message"
QUEUED, SENDING, SENT, BLOCKED, FAILED = "queued", "sending", "sent", "blocked", "failed"
EXPIRED = "expired"
OWNER_EVENT_TTL = timedelta(hours=24)
"""An owner event older than this when claimed is stale news: it is counted, not sent."""
SEND_TIMEOUT = 10
"""Seconds one `sendMessage` may take, well inside `LEASE`."""
LEASE = timedelta(minutes=5)
NO_OWNER_DELAY = timedelta(hours=1)
"""How long an owner event waits when no admin Telegram ID is set yet."""
ACCEPTED = Job.payload["accepted_ns"].as_numeric(20, 0)
"""Order of acceptance: nanoseconds of the system clock when the message was queued."""
PAUSE_KEY = "outbox-paused"
"""`v5_settings` row while Telegram refuses the bot token: digest of `ctx.bot.token`, since and
the last `getMe` probe."""
PROBE_INTERVAL = timedelta(minutes=10)
OPEN, PAUSED, PROBE = "open", "paused", "probe"
PAUSE_RECORD = "outbox:paused"
FAILED_HINT = (
    "Сообщение не доставлено и больше не отправляется. Если в нём была ссылка на оплату или "
    "подписку, передайте её пользователю сами."
)
EXPIRED_HINT = (
    "Эти события владельцу не отправлены: за сутки бот их так и не доставил, и они устарели. "
    "Проверьте заявки, обращения и операции в панели."
)
PAUSE_HINT = (
    "Отправка сообщений бота приостановлена: Telegram не принимает токен бота. Укажите верный "
    "токен в настройках, после смены токена сообщения уйдут сами."
)

OWNER_TITLES = {
    "withdrawal_requested": "Новая заявка на вывод",
    "withdrawal_cancelled": "Заявка на вывод отменена пользователем",
    "support_ticket": "Новое обращение в поддержку",
    "support_message": "Новое сообщение в обращении",
    "operations_attention": "Операции требуют внимания",
}


def owner_text(event: OwnerEvent) -> str:
    """Telegram HTML of an owner event: a title, then the details as «label: value» lines."""
    title = OWNER_TITLES.get(event.kind, "Событие бота")
    lines = [f"<b>{html.escape(title)}</b>"]
    lines += [f"{html.escape(label)}: {html.escape(value)}" for label, value in event.details]
    lines.append(f"Номер: <code>{html.escape(event.subject_id)}</code>")
    return "\n".join(lines)


def _buttons(message: Outgoing) -> list[list[dict[str, Any]]]:
    return [
        [
            {
                "text": button.text,
                "callback_data": button.callback_data,
                "url": button.url,
                "style": button.style,
                **({"copy_text": button.copy_text} if button.copy_text is not None else {}),
            }
            for button in row
        ]
        for row in message.buttons
    ]


TICKET_EVENTS = frozenset({"support_ticket", "support_message"})
TICKET_ACTION = "adm.ticket"
"""Stable action of «Открыть обращение» (`telegram_admin/tickets.py`), row 3.7."""


def owner_buttons(kind: str, subject_id: str) -> tuple[tuple[Button, ...], ...]:
    """«Открыть обращение» under a ticket event, `a:adm.ticket:<uuid>`; nothing for the rest."""
    if kind not in TICKET_EVENTS:
        return ()
    try:
        ticket = str(UUID(subject_id))
    except ValueError:
        return ()
    return ((Button("Открыть обращение", callback_data=f"a:{TICKET_ACTION}:{ticket}"),),)


def _outgoing(payload: dict[str, Any]) -> Outgoing:
    if payload["to"] == "owner":
        event = payload["event"]
        return Outgoing(
            text=owner_text(
                OwnerEvent(
                    kind=event["kind"],
                    subject_id=event["subject_id"],
                    details=tuple((label, value) for label, value in event["details"]),
                )
            ),
            buttons=owner_buttons(event["kind"], event["subject_id"]),
        )
    return Outgoing(
        text=payload["text"],
        buttons=tuple(
            tuple(Button(**button) for button in row) for row in payload.get("buttons", ())
        ),
        disable_preview=payload.get("disable_preview", True),
    )


def expired(payload: dict[str, Any], moment: datetime) -> bool:
    """Whether a queued message is too old to send: only owner events expire."""
    accepted = utc(datetime.fromisoformat(payload["accepted_at"]))
    return payload["to"] == "owner" and moment - accepted > OWNER_EVENT_TTL


def _account_id(customer_id: str) -> int:
    if not customer_id.isdigit() or len(customer_id) > 18:
        raise NotFound("Пользователь не найден.")
    return int(customer_id)


OWNER_KEY = "outbox.owner"
"""`ctx.extra` key of the owner's Telegram ID as the running process took it at its start."""


def owner_chat(owner: object, admin_ids: list[int]) -> int | None:
    """The chat of owner events: the process's owner while still an admin, else the first admin.

    A reorder of the list without a restart then never moves owner events away from the owner.
    """
    if owner is not None and str(owner).isdecimal() and int(str(owner)) in admin_ids:
        return int(str(owner))
    return admin_ids[0] if admin_ids else None


class StandaloneOutbox:
    """`Outbox` of the installation over `v5_jobs`."""

    def __init__(self, ctx: StandaloneContext):
        self.ctx = ctx
        self._probed = False
        """Whether this process asked `getMe` about a pause yet; the first round always asks."""

    def __repr__(self) -> str:
        return "<StandaloneOutbox>"

    # Port

    async def to_customer(
        self, s: ShopScope, customer_id: str, message: Outgoing, request_key: str
    ) -> None:
        """Queues the message to the customer once per customer and `request_key`."""
        check_scope(self.ctx, s)
        _account_id(customer_id)
        with temporary_errors():
            await self.ctx.run(self.queue_customer_in, customer_id, message, request_key)

    async def to_owner(self, s: ShopScope, event: OwnerEvent, request_key: str) -> None:
        """Queues an event for the admin chat once per `request_key` (spec 2.6)."""
        check_scope(self.ctx, s)
        with temporary_errors():
            await self.ctx.run(self.queue_owner_in, event, request_key)

    # Queueing inside a transaction of the caller

    def queue_customer_in(
        self,
        customer_id: str,
        message: Outgoing,
        request_key: str,
        support_message_id: int | None = None,
    ) -> None:
        """`to_customer` synchronously; joins a transaction this context has open in the thread.

        With `support_message_id` the sender records the outcome on that support message
        (`support.delivery_in`, row 3.6a).
        """
        account_id = _account_id(customer_id)
        payload: dict[str, Any] = {
            "to": "customer",
            "customer_id": customer_id,
            "request_key": request_key,
            "text": message.text,
            "buttons": _buttons(message),
            "disable_preview": message.disable_preview,
        }
        if support_message_id is not None:
            payload["support_message_id"] = support_message_id
        key = f"outbox:customer:{account_id}:" + digest(request_key)
        self._queue(key, account_id, payload)

    def queue_owner_in(self, event: OwnerEvent, request_key: str) -> None:
        """`to_owner` synchronously; joins a transaction this context has open in the thread."""
        payload = {
            "to": "owner",
            "request_key": request_key,
            "event": {
                "kind": event.kind,
                "subject_id": event.subject_id,
                "details": [list(pair) for pair in event.details],
            },
        }
        self._queue("outbox:owner:" + digest(request_key), None, payload)

    def _queue(self, key: str, account_id: int | None, payload: dict[str, Any]) -> None:
        # Order of acceptance for the sender and the harness; the clock may stand still in tests.
        payload["accepted_ns"] = time.time_ns()
        payload["accepted_at"] = self.ctx.clock.now().isoformat()
        with self.ctx.transaction() as session:
            if account_id is not None and session.get(Account, account_id) is None:
                raise NotFound("Пользователь не найден.")
            session.execute(
                insert(Job)
                .values(
                    id=str(uuid4()),
                    key=key,
                    kind=KIND,
                    account_id=account_id,
                    payload=payload,
                    state=QUEUED,
                    attempts=0,
                    available_at=self.ctx.clock.now(),
                )
                .on_conflict_do_nothing(index_elements=[Job.key])
            )

    # Sender

    async def deliver_due(
        self, limit: int = 20, *, deadline: float | None = None, send_timeout: float = SEND_TIMEOUT
    ) -> int:
        """Sends due messages through `ctx.bot`; returns how many Telegram accepted.

        With a `deadline` (`time.monotonic()`), a round never runs past it and never leaves a
        message leased (row 3.7): it claims only as many rows as there are send timeouts left,
        claims again while time remains, and releases a claimed row it has no time to send.
        """
        bot = self.ctx.bot
        if bot is None:
            return 0
        install, _ = await self.ctx.port("settings").install()
        owner = owner_chat(self.ctx.extra.get(OWNER_KEY), install.telegram.admin_ids)
        # The pause belongs to the token the bot sends with, not to the saved setting: a new
        # token in the settings reaches `ctx.bot` only after a restart.
        token_digest = digest(str(getattr(bot, "token", "")))
        if not await self._sending_allowed(bot, token_digest):
            return 0

        def slots() -> int:
            if deadline is None:
                return limit
            return int(max(0.0, deadline - time.monotonic()) // send_timeout)

        sent, unauthorized, left = 0, False, limit
        while left > 0 and not unauthorized and (batch := min(left, slots())) > 0:
            with temporary_errors():
                claims = await self.ctx.run(self._claim, batch, owner)
            left -= batch
            for claim in claims:
                if claim.chat_id is None:
                    outcome = _Outcome(QUEUED, "owner_chat_missing", NO_OWNER_DELAY)
                elif unauthorized:
                    outcome = _Outcome(QUEUED, "telegram_auth_failed", timedelta())
                elif slots() < 1:
                    # No time for one more send: back to the queue, not leased for `LEASE`.
                    with temporary_errors():
                        await self.ctx.run(self._release, claim)
                    continue
                else:
                    outcome = await self._attempt(bot, claim, send_timeout)
                    if outcome.error == "telegram_auth_failed":
                        unauthorized = True
                        with temporary_errors():
                            await self.ctx.run(self._pause, token_digest)
                sent += outcome.state == SENT
                with temporary_errors():
                    await self.ctx.run(self._finish, claim, outcome)
            if len(claims) < batch:
                break
        return sent

    async def _attempt(self, bot: Bot, claim: _Claim, send_timeout: float) -> _Outcome:
        """One send; an error that is not Telegram's fails this row alone (row 3.7).

        Such a row (a message aiogram cannot build, a bug) counts as a failed attempt, so it ends
        `failed` with a record after `GIVE_UP_AFTER`; only the error type is logged.
        """
        try:
            return await self._send(bot, claim.chat_id, claim.message, send_timeout)
        except Exception as error:  # noqa: BLE001 -- one poison row must not stop the round
            log.error("operation=outbox_send result=error error_type=%s", type(error).__name__)
            return _Outcome(QUEUED, "send_error", counts=True)

    # Pause while Telegram refuses the token

    async def _sending_allowed(self, bot: Bot, token_digest: str) -> bool:
        """False while Telegram refuses this bot's token.

        The pause lifts when the bot runs with another token, when the owner marks its record
        «Решено» (sending resumes; a new 401 pauses again with a new record), or when `getMe`
        answers: at the first round of the process and then every `PROBE_INTERVAL`.
        """
        with temporary_errors():
            state = await self.ctx.run(self._pause_state, token_digest, not self._probed)
        if state == PAUSED:
            return False
        if state == PROBE:
            from aiogram.exceptions import TelegramAPIError, TelegramNetworkError

            self._probed = True
            try:
                await bot.get_me()
            except (TelegramAPIError, TelegramNetworkError, TemporaryFailure):
                return False
            with temporary_errors():
                await self.ctx.run(self._lift)
        return True

    def _pause_state(self, token_digest: str, probe_now: bool) -> str:
        moment = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            marker = session.scalar(
                select(Setting).where(Setting.key == PAUSE_KEY).with_for_update()
            )
            if marker is None:
                return OPEN
            record = stored_record(session, "delivery", PAUSE_RECORD)
            if marker.value.get("token") != token_digest or record is None or record.resolved:
                self._lift_in(session, marker)
                return OPEN
            probed = marker.value.get("probed_at")
            if (
                not probe_now
                and probed
                and moment - datetime.fromisoformat(probed) < PROBE_INTERVAL
            ):
                return PAUSED
            marker.value = {**marker.value, "probed_at": moment.isoformat()}
            return PROBE

    def _lift(self) -> None:
        with self.ctx.transaction() as session:
            marker = session.scalar(
                select(Setting).where(Setting.key == PAUSE_KEY).with_for_update()
            )
            if marker is not None:
                self._lift_in(session, marker)

    @staticmethod
    def _lift_in(session: Session, marker: Setting) -> None:
        session.delete(marker)
        close_operation(session, "delivery", PAUSE_RECORD)

    def _pause(self, token_digest: str) -> None:
        moment = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            marker = session.get(Setting, PAUSE_KEY)
            if marker is not None:
                return
            session.add(
                Setting(
                    key=PAUSE_KEY,
                    value={
                        "token": token_digest,
                        "since": moment.isoformat(),
                        "probed_at": moment.isoformat(),
                    },
                )
            )
            put_operation(
                session,
                OperationRecord(
                    kind="delivery",
                    id=PAUSE_RECORD,
                    state="blocked",
                    created_at=moment,
                    details=(
                        ("Причина", "Telegram отклонил токен бота (401)"),
                        ("С", moment.isoformat(timespec="seconds")),
                    ),
                    hint=PAUSE_HINT,
                    can_resolve=True,
                ),
                reopen=True,
            )

    # Claim, send, finish

    def _claim(self, limit: int, owner: int | None) -> list[_Claim]:
        moment = self.ctx.clock.now()
        claims, stale = [], {}
        with self.ctx.transaction() as session:
            rows = session.scalars(
                select(Job)
                .where(
                    Job.kind == KIND,
                    Job.state.in_([QUEUED, SENDING]),
                    Job.available_at <= moment,
                )
                .order_by(Job.available_at, ACCEPTED, Job.id)
                .limit(max(1, min(limit, 100)))
                .with_for_update(skip_locked=True)
            ).all()
            for row in rows:
                generation = None
                if expired(row.payload, moment):
                    kind = row.payload["event"]["kind"]
                    age = moment - utc(datetime.fromisoformat(row.payload["accepted_at"]))
                    row.state, row.last_error = EXPIRED, "owner_event_expired"
                    stale[kind] = stale.get(kind, 0) + 1
                    log.info(
                        "operation=outbox result=expired kind=%s age_h=%d",
                        kind,
                        age // timedelta(hours=1),
                    )
                    continue
                if row.payload["to"] == "owner":
                    chat_id = owner
                else:
                    account = session.get(Account, row.account_id)
                    if account is None or account.telegram_id is None:
                        row.state, row.last_error = FAILED, "recipient_missing"
                        _record_failed(session, row, moment)
                        _support_delivery(session, row, moment)
                        continue
                    if account.telegram_notifications_blocked:
                        row.state, row.last_error = BLOCKED, "telegram_blocked"
                        _support_delivery(session, row, moment)
                        continue
                    chat_id = account.telegram_id
                    generation = _activity(session, account.id)
                lease = uuid4().hex
                row.payload = {**row.payload, "lease": lease}
                row.state, row.available_at = SENDING, moment + LEASE
                claims.append(_Claim(row.id, lease, chat_id, generation, _outgoing(row.payload)))
            if stale:
                _record_expired(session, stale, moment)
        return claims

    async def _send(
        self, bot: Bot, chat_id: int, message: Outgoing, send_timeout: float = SEND_TIMEOUT
    ) -> _Outcome:
        """The outcome of one attempt to send."""
        from aiogram.exceptions import (
            TelegramAPIError,
            TelegramForbiddenError,
            TelegramNetworkError,
            TelegramRetryAfter,
            TelegramServerError,
            TelegramUnauthorizedError,
        )
        from aiogram.types import (
            CopyTextButton,
            InlineKeyboardButton,
            InlineKeyboardMarkup,
            LinkPreviewOptions,
        )

        markup = (
            InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=button.text,
                            callback_data=button.callback_data,
                            url=button.url,
                            style=button.style,
                            copy_text=None
                            if button.copy_text is None
                            else CopyTextButton(text=button.copy_text),
                        )
                        for button in row
                    ]
                    for row in message.buttons
                ]
            )
            if message.buttons
            else None
        )
        try:
            await bot.send_message(
                chat_id,
                message.text,
                parse_mode="HTML",
                reply_markup=markup,
                link_preview_options=LinkPreviewOptions(is_disabled=message.disable_preview),
                request_timeout=send_timeout,
            )
        except TelegramRetryAfter as error:
            return _Outcome(QUEUED, "telegram_rate_limited", timedelta(seconds=error.retry_after))
        except TelegramForbiddenError:
            return _Outcome(BLOCKED, "telegram_blocked")
        except TelegramUnauthorizedError:
            return _Outcome(QUEUED, "telegram_auth_failed", timedelta())
        except (TelegramServerError, TelegramNetworkError, TemporaryFailure):
            return _Outcome(QUEUED, "telegram_temporary_failure", counts=True)
        except TelegramAPIError as error:
            log.error("operation=outbox_send error_type=%s", type(error).__name__)
            return _Outcome(FAILED, "telegram_rejected")
        return _Outcome(SENT)

    def _finish(self, claim: _Claim, outcome: _Outcome) -> None:
        moment = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            row = session.scalar(select(Job).where(Job.id == claim.id).with_for_update())
            if row is None or row.state != SENDING or row.payload.get("lease") != claim.lease:
                return  # the lease ran out and another sender owns the message now
            state, delay = outcome.state, outcome.delay
            if outcome.counts:
                row.attempts += 1
                delay = backoff(row.attempts)
                accepted = datetime.fromisoformat(row.payload["accepted_at"])
                if moment - utc(accepted) > GIVE_UP_AFTER:
                    state = FAILED
            row.payload = {k: v for k, v in row.payload.items() if k != "lease"}
            row.state, row.last_error = state, outcome.error
            if state == QUEUED:
                row.available_at = moment + (delay or timedelta())
            elif state == FAILED or (state == BLOCKED and row.payload["to"] == "owner"):
                _record_failed(session, row, moment)
            elif state == BLOCKED:
                self._block(session, row, claim)
            _support_delivery(session, row, moment)

    def _release(self, claim: _Claim) -> None:
        """A claimed row the round had no time to send: due again now, no attempt counted."""
        with self.ctx.transaction() as session:
            row = session.scalar(select(Job).where(Job.id == claim.id).with_for_update())
            if row is None or row.state != SENDING or row.payload.get("lease") != claim.lease:
                return
            row.payload = {k: v for k, v in row.payload.items() if k != "lease"}
            row.state, row.available_at = QUEUED, self.ctx.clock.now()

    @staticmethod
    def _block(session: Session, row: Job, claim: _Claim) -> None:
        """Marks the account blocked unless the customer wrote to the bot since the claim."""
        account = session.scalar(
            select(Account)
            .where(Account.id == row.account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            account is not None
            and account.telegram_id == claim.chat_id
            and _activity(session, account.id) == claim.generation
        ):
            account.telegram_notifications_blocked = True


def _support_delivery(session: Session, row: Job, at: datetime) -> None:
    """A final outcome of a support answer goes onto its message (row 3.6a)."""
    if row.state in (SENT, BLOCKED, FAILED) and "support_message_id" in row.payload:
        from .support import delivery_in

        delivery_in(session, row.payload["support_message_id"], row.state, row.last_error, at)


@dataclass(frozen=True)
class _Claim:
    id: str
    lease: str
    chat_id: int | None
    generation: Any
    """`telegram-activity:<account>` at the claim; a 403 blocks only if it did not change."""
    message: Outgoing


@dataclass(frozen=True)
class _Outcome:
    state: str
    error: str | None = None
    delay: timedelta | None = None
    counts: bool = False
    """A real failed attempt: it grows the delay and counts toward `GIVE_UP_AFTER`."""


def _activity(session: Session, account_id: int) -> Any:
    """The generation `NotificationService.resume_telegram` writes when the customer is back."""
    marker = session.get(Setting, f"telegram-activity:{account_id}", populate_existing=True)
    return marker.value if marker is not None else None


def _record_failed(session: Session, row: Job, at: datetime) -> None:
    payload = row.payload
    recipient = "владелец" if payload["to"] == "owner" else f"пользователь {payload['customer_id']}"
    what = payload["event"]["kind"] if payload["to"] == "owner" else "сообщение"
    put_operation(
        session,
        OperationRecord(
            kind="delivery",
            id="outbox:" + row.id,
            state=row.state,
            created_at=at,
            details=(
                ("Получатель", recipient),
                ("Что", what),
                ("Ошибка", row.last_error or ""),
                ("Попыток", str(row.attempts)),
            ),
            hint=FAILED_HINT,
            can_resolve=True,
        ),
    )


def announced_in(session: Session, request_key: str) -> bool:
    """Whether an owner message queued with exactly `request_key` is in the outbox."""
    row = session.scalar(
        select(Job).where(Job.kind == KIND, Job.key == "outbox:owner:" + digest(request_key))
    )
    return row is not None and row.payload.get("request_key") == request_key


def _record_expired(session: Session, counts: dict[str, int], at: datetime) -> None:
    """Adds expired owner events to the record of the day, keeping its token while it is open,
    so the owner is told once a day however many rounds expire events."""
    identifier = f"outbox:expired:{at.date().isoformat()}"
    stored = stored_record(session, "delivery", identifier)
    kinds = {title: kind for kind, title in OWNER_TITLES.items()}
    total = {kinds.get(label, label): int(n) for label, n in stored.details} if stored else {}
    for kind, count in counts.items():
        total[kind] = total.get(kind, 0) + count
    put_operation(
        session,
        OperationRecord(
            kind="delivery",
            id=identifier,
            state=EXPIRED,
            created_at=at,
            details=tuple(
                sorted((OWNER_TITLES.get(kind, kind), str(n)) for kind, n in total.items() if n)
            ),
            hint=EXPIRED_HINT,
            token=stored.token if stored is not None and not stored.resolved else None,
            can_resolve=True,
        ),
    )


def make(ctx: StandaloneContext) -> StandaloneOutbox:
    return StandaloneOutbox(ctx)
