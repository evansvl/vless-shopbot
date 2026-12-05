"""Section «Поддержка»: support through the bot as tickets (plan row 3.6a, spec 8.3, 8.7).

The customer opens the section from the main menu (menu action `support`, entry `SUPPORT` of the
menu registry, always shown), from `/paysupport` or the FAQ (`contact_rows`), or with a stable button `a:support` in a message the
bot sent outside a reply: «Ответить» under the team's answer and «Написать в поддержку» under
«обращение закрыто» (`answer_message`, `closed_message`). The section waits for one message:
text, a photo or a file, the caption optional. Every accepted message goes through
`SupportDesk.open_or_append`: the first one opens a ticket («Обращение #12 принято, ответ придёт
сюда»), the next ones join the open ticket until the team closes it. The bot keeps waiting after
each message, so a text and then a screenshot land in the same ticket.

Limits (10 messages an hour, 3 new tickets a day) are the port's: `LimitReached` becomes the
«подождите» screen and the bot keeps waiting. Owner notifications, the answer of the team and the
hand-over to the platform (hosted only) belong to the implementations and the cabinet; the core
only renders the messages they deliver (`answer_message`, `closed_message`).

Emoji come from `ui.ICONS`; the two this section adds («✍️» to write, «🔗» for the extra contact)
are kept here until the shared theme has them.
"""

from __future__ import annotations

from collections.abc import Callable

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from ..conversations import Action, Expecting, OnAction, OnStable, stable_callback
from ..errors import LimitReached, NotFound
from ..middleware import UpdateContext
from ..models import TICKET_BODY_LIMIT, Button, Outgoing, Ticket
from ..texts import html_escape
from . import ScreenDeps
from .menu import SUPPORT, MenuEntry, MenuFacts
from .ui import card, label, nav_row

__all__ = [
    "AWAIT",
    "SECTION",
    "STABLE",
    "answer_message",
    "await_ticket",
    "closed_message",
    "contact_rows",
    "register",
]

SECTION = "support"
"""Menu action of the section (`m:<token>`), for the main menu and other screens."""
STABLE = "support"
"""Stable action `a:support` of buttons in messages sent outside a reply."""
AWAIT = "support_message"
"""Name of the awaited input: the next message goes to the ticket."""
MAIN = "main"
"""Menu action of the main menu (row 3.2)."""

ICON_WRITE = "✍️"
ICON_LINK = "🔗"

TextsFn = Callable[..., str]


def register(router: Router, deps: ScreenDeps) -> None:
    """The section, its main menu entry, its stable button and the awaited message."""
    deps.menu.add(MenuEntry("support", SUPPORT, menu_button))
    support = Router(name="support")
    support.callback_query.register(open_section, OnAction(SECTION))
    support.callback_query.register(open_from_message, OnStable(STABLE))
    # A command such as /start while the bot waits goes to its own screen, not to the ticket;
    # a Stars payment or refund always reaches the payment screens.
    support.message.register(
        take_message,
        Expecting(AWAIT),
        ~F.text.startswith("/"),
        F.successful_payment.is_(None),
        F.refunded_payment.is_(None),
    )
    router.include_router(support)


# Entries for other screens


def menu_button(ctx: UpdateContext, facts: MenuFacts) -> Button:
    """«💬 Поддержка» of the main menu: always shown, it cannot be switched off (spec 8.3)."""
    return ctx.button(label("support", ctx.texts("button_support")), SECTION)


def contact_rows(ctx: UpdateContext) -> list[list[Button]]:
    """«Написать в поддержку» and below it the extra contact, for `/paysupport` and the FAQ.

    The extra contact is `support.extra_contact`, where the support link of older versions
    moved (spec 8.7); without it only the ticket button is shown.
    """
    rows = [[ctx.button(f"{ICON_WRITE} {ctx.texts('button_support_write')}", SECTION)]]
    return rows + _extra_contact(ctx)


def answer_message(texts: TextsFn, seq: int, body: str) -> Outgoing:
    """The team's answer as the customer gets it, with «Ответить» (spec 8.7).

    `texts` renders a catalog key with the shop's overrides (`middleware.Texts`). The body is
    plain text of the team and is escaped here.
    """
    text = card("support", texts("support_title"), texts("ticket_answer", n=seq))
    text += f"\n\n{html_escape(body)}"
    reply = Button(
        f"{ICON_WRITE} {texts('button_ticket_reply')}", callback_data=stable_callback(STABLE)
    )
    return Outgoing(text=text, buttons=((reply,),))


def closed_message(texts: TextsFn, seq: int) -> Outgoing:
    """«Обращение #N закрыто» with a button to write again (spec 8.7)."""
    text = card("support", texts("support_title"), texts("ticket_closed", n=seq))
    write = Button(
        f"{ICON_WRITE} {texts('button_support_write')}", callback_data=stable_callback(STABLE)
    )
    return Outgoing(text=text, buttons=((write,),))


# Handlers


async def open_section(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    """The section from a menu button: edits the screen and waits for the message."""
    await ctx.show(*await _section(ctx))


async def open_from_message(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    """The section from «Ответить» or «Написать в поддержку» in a sent message.

    A new message, so the team's answer above the button stays in the chat.
    """
    await ctx.send(*await _section(ctx))


async def take_message(message: Message, ctx: UpdateContext) -> None:
    """Adds the message to the open ticket or opens one; the bot keeps waiting."""
    customer = _customer_id(ctx)
    body, file_id = _content(message)
    ctx.conversation.expect(AWAIT)
    if body is None and file_id is None:
        await ctx.send(_screen(ctx, ctx.texts("support_unsupported")), _done_rows(ctx))
        return
    if body is not None and len(body) > TICKET_BODY_LIMIT:
        text = ctx.texts("support_too_long", limit=TICKET_BODY_LIMIT)
        await ctx.send(_screen(ctx, text), _done_rows(ctx))
        return
    desk = ctx.backends.support_desk
    try:
        ticket = await desk.open_or_append(ctx.scope, customer, body, file_id, ctx.request_key())
    except LimitReached:
        await ctx.send(_screen(ctx, ctx.texts("ticket_rate_limited")), _done_rows(ctx))
        return
    key = "ticket_opened" if ticket.just_opened else "ticket_message_added"
    await ctx.send(_screen(ctx, ctx.texts(key, n=ticket.seq)), _done_rows(ctx))


# Screens


async def await_ticket(ctx: UpdateContext) -> str | None:
    """Waits for the next message as a ticket message; the line about the open ticket, if any.

    For the section and `/paysupport`: the message then goes through `take_message`, so the
    one open ticket and the limits apply as in the section.
    """
    tickets = await ctx.backends.support_desk.tickets(ctx.scope, _customer_id(ctx))
    ctx.conversation.expect(AWAIT)
    current = _current(tickets)
    if current is None:
        return None
    key = "support_ticket_answered" if current.status == "answered" else "support_ticket_open"
    return ctx.texts(key, n=current.seq)


async def _section(ctx: UpdateContext) -> tuple[str, list[list[Button]]]:
    body = ctx.texts("support_intro")
    current = await await_ticket(ctx)
    if current is not None:
        body += "\n\n" + current
    return _screen(ctx, body), [*_extra_contact(ctx), nav_row(ctx)]


def _current(tickets: list[Ticket]) -> Ticket | None:
    """The ticket a new message joins: the customer has at most one that is not closed."""
    return next((ticket for ticket in tickets if ticket.status != "closed"), None)


def _screen(ctx: UpdateContext, body: str) -> str:
    return card("support", ctx.texts("support_title"), body)


def _extra_contact(ctx: UpdateContext) -> list[list[Button]]:
    url = ctx.settings.support.extra_contact
    if not url:
        return []
    return [[ctx.link_button(f"{ICON_LINK} {ctx.texts('button_support_extra')}", str(url))]]


def _done_rows(ctx: UpdateContext) -> list[list[Button]]:
    return [[ctx.button(label("main", ctx.texts("button_main")), MAIN, style="danger")]]


def _content(message: Message) -> tuple[str | None, str | None]:
    """Text or caption and the `file_id` of a photo (the largest size) or a file."""
    file_id = None
    if message.photo:
        file_id = message.photo[-1].file_id
    elif message.document is not None:
        file_id = message.document.file_id
    elif message.text is None:
        return None, None  # stickers, voice, video and the rest are not taken
    raw = message.text if message.text is not None else message.caption
    body = raw if raw and raw.strip() else None
    return body, file_id


def _customer_id(ctx: UpdateContext) -> str:
    if ctx.customer is None:
        raise NotFound()
    return ctx.customer.id
