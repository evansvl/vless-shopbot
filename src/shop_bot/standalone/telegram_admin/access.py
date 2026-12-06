"""Who is an admin of the core bot: `install.telegram.admin_ids`, read on every update (row 3.7).

`IsAdmin` guards the whole admin router: a user who is not in the list now (a stranger, an admin
removed a moment ago) falls through to the shop screens, where an admin button is unknown and
opens the main menu. Only private chats count. The same reading answers the core's
`start.staff` option, so the menu entry and the channel exemption follow the same list.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram.filters import Filter
from aiogram.types import CallbackQuery, Message

from vless_shopbot_core.middleware import UpdateContext

from ..context import StandaloneContext

AdminIds = Callable[[], Awaitable[frozenset[int]]]


def admin_ids(sctx: StandaloneContext) -> AdminIds:
    """The admin list read now by `current_admin_ids`, the one reader of the installation."""
    from ..jobs import temporary_errors
    from ..settings import current_admin_ids

    async def read() -> frozenset[int]:
        with temporary_errors():
            ids = await asyncio.to_thread(current_admin_ids, sctx.db, sctx.env)
        return frozenset(int(value) for value in ids)

    return read


def _private(event: Any) -> bool:
    if isinstance(event, CallbackQuery):
        event = event.message if isinstance(event.message, Message) else None
    return isinstance(event, Message) and event.chat.type == "private"


class IsAdmin(Filter):
    """A private update of a user who is in the admin list at this moment."""

    def __init__(self, read: AdminIds):
        self.read = read

    async def __call__(self, event: Any, ctx: UpdateContext | None = None) -> bool:
        if ctx is None or ctx.user is None or ctx.customer is None or not _private(event):
            return False
        return ctx.user.id in await self.read()


def staff(read: AdminIds) -> Callable[[UpdateContext], Awaitable[bool]]:
    """The core's `start.staff` option over the same list."""

    async def is_staff(ctx: UpdateContext) -> bool:
        return ctx.user is not None and ctx.user.id in await read()

    return is_staff
