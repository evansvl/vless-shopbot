"""Who is an admin of the core bot: `install.telegram.admin_ids`, read on every update (row 3.7).

`IsAdmin` guards the whole admin router: a user who is not in the list now (a stranger, an admin
removed a moment ago) falls through to the shop screens, where an admin button is unknown and
opens the main menu. Only private chats count. The same reading answers the core's
`start.staff` option, so the menu entry and the channel exemption follow the same list.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram.filters import Filter
from aiogram.types import CallbackQuery, InaccessibleMessage, Message

from vless_shopbot_core.middleware import UpdateContext

from ..context import StandaloneContext

AdminIds = Callable[[UpdateContext | None], Awaitable[frozenset[int]]]

SHARED_FOR = 30.0
"""Seconds one update's reading is shared: a repeat of the update later reads again."""
_KEPT = 256


def admin_ids(sctx: StandaloneContext) -> AdminIds:
    """The admin list read by `current_admin_ids`, the one reader of the installation.

    Read once per update (review of 010d612): the admin filter, the channel gate and the menu
    of one update share the reading, and the next update reads again, so a removal applies on
    it. Without an update context the list is read every time.
    """
    from ..jobs import temporary_errors
    from ..settings import current_admin_ids

    shared: OrderedDict[int, tuple[float, frozenset[int]]] = OrderedDict()

    async def read(ctx: UpdateContext | None = None) -> frozenset[int]:
        key = ctx.update.update_id if ctx is not None else None
        now = time.monotonic()
        if key is not None and key in shared and now - shared[key][0] < SHARED_FOR:
            return shared[key][1]
        with temporary_errors():
            ids = await asyncio.to_thread(current_admin_ids, sctx.db, sctx.env)
        result = frozenset(int(value) for value in ids)
        if key is not None:
            shared[key] = (now, result)
            shared.move_to_end(key)
            while len(shared) > _KEPT:
                shared.popitem(last=False)
        return result

    return read


def _private(event: Any) -> bool:
    """A private chat: a message there, or a button under a message there.

    A button under an old message Telegram no longer gives (`InaccessibleMessage`) counts when
    its chat is the presser's own private chat; an inline-mode button has no chat and does not.
    """
    if isinstance(event, CallbackQuery):
        message = event.message
        if isinstance(message, InaccessibleMessage):
            return message.chat.type == "private" and message.chat.id == event.from_user.id
        event = message if isinstance(message, Message) else None
    return isinstance(event, Message) and event.chat.type == "private"


class IsAdmin(Filter):
    """A private update of a user who is in the admin list at this moment."""

    def __init__(self, read: AdminIds):
        self.read = read

    async def __call__(self, event: Any, ctx: UpdateContext | None = None) -> bool:
        if ctx is None or ctx.user is None or ctx.customer is None or not _private(event):
            return False
        return ctx.user.id in await self.read(ctx)


def staff(read: AdminIds) -> Callable[[UpdateContext], Awaitable[bool]]:
    """The core's `start.staff` option over the same list."""

    async def is_staff(ctx: UpdateContext) -> bool:
        return ctx.user is not None and ctx.user.id in await read(ctx)

    return is_staff
