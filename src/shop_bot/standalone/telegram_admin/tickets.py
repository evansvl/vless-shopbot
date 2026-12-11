"""Support tickets in the Telegram admin (row 3.7, commit 13, design 7) [S].

«Обращения (N)»: the open and answered lists with pages, a thread, «Ответить» (awaits the
answer as text) and «Закрыть» with a confirmation; «Открыть обращение» under the owner's ticket
events (`a:adm.ticket:<uuid>`, drawn by `outbox.owner_buttons`). New in row 3.7, not from shipap.

The owner side is the web panel's `SupportInbox`, which checks nobody: every call is preceded by
`authorize_admin(actor, "messages_write")` on the server (`AdminHost.call_checked`). Owner
answers Q6 and Q7 until the owner gives them: every admin with `messages_write` answers; a
customer's file is a link to the web ticket page, it is not resent. The answer passes
`ctx.request_key("ticket_reply")`, so a repeated update answers once.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from uuid import UUID

from aiogram import F, Router
from aiogram.filters import Filter
from aiogram.types import CallbackQuery, Message

from vless_shopbot_core.conversations import Action, Expecting, OnAction
from vless_shopbot_core.middleware import ESCAPING, UpdateContext

from . import texts
from .host import AdminHost
from .render import Html, esc, field

LIST, THREAD, ANSWER, CLOSE, CLOSE_OK = (
    "adm.tickets",
    "adm.ticket.one",
    "adm.ticket.answer",
    "adm.ticket.close",
    "adm.ticket.close.ok",
)
STABLE = "adm.ticket"
INPUT = "adm.ticket.in"
CAPABILITY = "messages_write"
log = logging.getLogger(__name__)
PAGE_SIZE = 8
LISTS = {"open": "Ждут ответа", "answered": "С ответом"}
AUTHORS = {"user": "Пользователь", "team": "Поддержка"}


THREAD_BUDGET, MESSAGE_LIMIT = 3000, 700
"""Visible characters of the shown messages and of one message: with the header the thread
stays under Telegram's 4096 (UTF-16 units, as Telegram counts them)."""


def units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def fitting(thread: list[Any]) -> list[tuple[Any, str]]:
    """The newest messages that fit the budget, oldest first; a long one ends with «…»."""
    shown: list[tuple[Any, str]] = []
    used = 0
    for item in reversed(thread):
        text = item.body or ""
        if units(text) > MESSAGE_LIMIT:
            text = (
                text.encode("utf-16-le")[: 2 * (MESSAGE_LIMIT - 1)].decode("utf-16-le", "ignore")
                + "…"
            )
        cost = units(text) + 60  # the author line and the file line
        if used + cost > THREAD_BUDGET:
            break
        shown.append((item, text))
        used += cost
    return shown[::-1]


def ticket_of(value: object) -> str | None:
    try:
        return str(UUID(str(value))) if value is not None else None
    except ValueError:
        return None


class OpenTicket(Filter):
    """«Открыть обращение» of an owner event: `a:adm.ticket:<uuid>`."""

    async def __call__(
        self, query: CallbackQuery, action: Action | None = None, ctx: UpdateContext | None = None
    ) -> bool | dict[str, Any]:
        if action is None or not action.stable or action.name != STABLE or ctx is None:
            return False
        await ctx.answer()
        return {"ticket": ticket_of(action.data.get("id"))}


def register(router: Router, console: Any, inbox: Any, web: str | None) -> None:
    async def allowed(host: AdminHost, *, keep_input: bool = False) -> bool:
        if not keep_input:
            host.ctx.conversation.finish()
        if inbox is not None and await host.allowed(CAPABILITY):
            return True
        await host.unavailable()
        return False

    async def call(host: AdminHost, method: str, *args: Any, **kwargs: Any) -> Any:
        """`SupportInbox.<method>(...)` after `authorize_admin` (the inbox takes no actor)."""
        await host.call("authorize_admin", CAPABILITY)
        return await asyncio.to_thread(getattr(inbox, method), *args, **kwargs)

    async def listing(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host):
            return
        status = action.data.get("status")
        status = status if status in LISTS else "open"
        page = action.data.get("page", 1)
        page = page if type(page) is int and 1 <= page <= 1000 else 1
        counts = await call(host, "counts")
        items = await call(host, "list", status, 500)
        visible = items[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
        body = [field(label, counts.get(key, 0)) for key, label in LISTS.items()] + [
            Html(""),
            esc(LISTS[status] + ":" if visible else "Обращений нет."),
        ]
        rows = [
            [
                host.button(
                    label,
                    LIST,
                    icon="messages",
                    style="primary" if key == status else None,
                    status=key,
                )
                for key, label in LISTS.items()
            ]
        ]
        for item in visible:
            body.append(esc(f"#{item.seq} · {item.customer_label} · {item.preview[:80]}"))
            rows.append(
                [
                    host.button(
                        f"#{item.seq} · {item.customer_label}"[:60],
                        THREAD,
                        icon="open",
                        ticket=item.id,
                    )
                ]
            )
        nav = []
        if page > 1:
            nav.append(host.button(texts.PREVIOUS, LIST, icon="prev", status=status, page=page - 1))
        if page * PAGE_SIZE < len(items):
            nav.append(host.button(texts.NEXT, LIST, icon="next", status=status, page=page + 1))
        await host.show("messages", "Обращения", body, [*rows, nav])

    async def show_thread(host: AdminHost, ticket: str) -> None:
        view, thread = await call(host, "thread", ticket)
        body = [
            field("Обращение", f"#{view.seq}"),
            field("Пользователь", view.customer_label),
            field("Состояние", view.status_label),
            Html(""),
        ]
        shown = fitting(thread)
        if hidden := len(thread) - len(shown):
            body += [esc(f"Скрыто сообщений: {hidden}. Вся переписка в веб-панели."), Html("")]
        for item, text in shown:
            who = AUTHORS.get(item.author, item.author)
            body.append(esc(f"{who} · {item.created_at:%d.%m.%Y %H:%M}"))
            if text:
                body.append(esc(text))
            if item.has_file:
                body.append(esc("Файл: откройте обращение в веб-панели."))
            body.append(Html(""))
        rows = []
        if view.status != "closed":
            rows.append([host.button("Ответить", ANSWER, icon="message", ticket=ticket)])
            rows.append(
                [host.button("Закрыть", CLOSE, icon="cancel", style="danger", ticket=ticket)]
            )
        if web:
            rows.append([host.link("Открыть в веб-панели", f"{web}/support/{ticket}")])
        await host.show("messages", "Обращение", body, rows, back=LIST)

    async def thread(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host):
            return
        if (ticket := ticket_of(action.data.get("ticket"))) is None:
            await host.stale()
            return
        await show_thread(host, ticket)

    async def opened(query: CallbackQuery, ctx: UpdateContext, ticket: str | None) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host):
            return
        if ticket is None:
            await host.stale()
            return
        await show_thread(host, ticket)

    async def answer(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host):
            return
        if (ticket := ticket_of(action.data.get("ticket"))) is None:
            await host.stale()
            return
        ctx.conversation.expect(INPUT, ticket=ticket)
        await host.show("message", "Ответ на обращение", [esc("Напишите ответ пользователю.")])

    async def on_answer(message: Message, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        ticket = ticket_of(ctx.conversation.draft.get("ticket"))
        if not await allowed(host, keep_input=True):
            return
        if ticket is None:
            ctx.conversation.finish()
            await host.stale()
            return
        await call(
            host,
            "reply",
            ticket,
            message.text or "",
            str(host.actor),
            request_key=ctx.request_key("ticket_reply"),
        )
        # The answer is saved and queued: never await it again. A failed handler would restore
        # the awaited input (`Conversation.save(keep_input=False)`), and the admin's next text
        # would be a second answer, so a failed render ends here with a short screen.
        ctx.conversation.finish()
        try:
            await show_thread(host, ticket)
        except ESCAPING:
            raise  # a repeat of this update has the same request key: one answer
        except Exception as error:  # noqa: BLE001
            log.warning("operation=ticket_thread result=failed error_type=%s", type(error).__name__)
            await host.show(
                "success_heading",
                "Ответ отправлен",
                [esc("Ответ сохранён и поставлен в очередь. Откройте обращение заново.")],
                back=LIST,
            )

    async def close(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host):
            return
        if (ticket := ticket_of(action.data.get("ticket"))) is None:
            await host.stale()
            return
        confirm = host.button(
            "Закрыть обращение", CLOSE_OK, icon="cancel", style="danger", ticket=ticket
        )
        await host.show(
            "confirm_heading",
            "Проверьте изменение",
            [esc("Закрыть обращение? Пользователь получит сообщение о закрытии.")],
            [[confirm]],
        )

    async def close_ok(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host):
            return
        if (ticket := ticket_of(action.data.get("ticket"))) is None:
            await host.stale()
            return
        await call(host, "close", ticket, str(host.actor))
        await show_thread(host, ticket)

    callback = router.callback_query
    callback.register(listing, OnAction(LIST))
    callback.register(thread, OnAction(THREAD))
    callback.register(answer, OnAction(ANSWER))
    callback.register(close, OnAction(CLOSE))
    callback.register(close_ok, OnAction(CLOSE_OK))
    callback.register(opened, OpenTicket())
    router.message.register(on_answer, Expecting(INPUT), F.text, ~F.text.startswith("/"))
