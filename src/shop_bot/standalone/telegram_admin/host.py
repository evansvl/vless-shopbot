"""One update of the Telegram admin: the actor, the console calls and the screens (row 3.7).

`AdminHost` is the old `AdminFlow.call` and `AdminFlow.show` of the shipap bot over the core's
`UpdateContext`: every `BotAdmin` call gets `ctx.customer.id` as the actor, never a value from a
button, and runs in a thread (the console is synchronous). The server checks the capability of
each call again (`authorize_admin`); the host checks it first only to show the right screen.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from vless_shopbot_core.middleware import UpdateContext
from vless_shopbot_core.models import Button

from . import texts
from .render import Html, card, esc, icon_label

MENU = "admin"
"""Menu action of the admin menu (`router.ADMIN`); «Назад» of a section leads there."""
MAIN = "main"
"""The core's main menu."""


class AdminHost:
    def __init__(self, ctx: UpdateContext, console: Any):
        if ctx.customer is None:
            raise RuntimeError("the admin needs the customer of the update")
        self.ctx, self.console = ctx, console
        self.actor = ctx.customer.id
        self._capabilities: frozenset[str] | None = None
        self._role: str | None = None

    async def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        """`BotAdmin.<method>(actor, ...)` in a thread."""
        return await asyncio.to_thread(getattr(self.console, method), self.actor, *args, **kwargs)

    async def call_checked(
        self, backend: Any, capability: str, method: str, *args: Any, **kwargs: Any
    ) -> Any:
        """`backend.<method>(actor, ...)` of a backend that checks no capability itself
        (`Admin`, `SupportInbox`): `authorize_admin(actor, capability)` on the server first."""
        await self.call("authorize_admin", capability)
        return await asyncio.to_thread(getattr(backend, method), self.actor, *args, **kwargs)

    async def _describe(self) -> None:
        if self._capabilities is None:
            info = await self.call("capabilities")
            self._capabilities = frozenset(info.get("capabilities") or ())
            self._role = str(info.get("staff_role") or "")

    async def capabilities(self) -> frozenset[str]:
        await self._describe()
        assert self._capabilities is not None
        return self._capabilities

    async def role(self) -> str:
        await self._describe()
        return self._role or ""

    async def allowed(self, capability: str | None) -> bool:
        return capability is None or capability in await self.capabilities()

    # Buttons

    def button(self, text: str, action: str, *, icon: str = "", style=None, **data: Any) -> Button:
        """A menu button (`m:<token>`): its action and data stay in this user's conversation."""
        return self.ctx.button(icon_label(icon, text), action, style=style, **data)

    @staticmethod
    def link(text: str, url: str, *, icon: str = "open") -> Button:
        return Button(icon_label(icon, text), url=url)

    def footer(
        self, back: str | None = MENU, back_data: Mapping[str, Any] | None = None
    ) -> list[Button]:
        """«Назад» to `back` with `back_data` (a card and its list page) and «Главное меню»."""
        row = []
        if back is not None:
            row.append(self.button(texts.BACK, back, icon="back", **(back_data or {})))
        row.append(self.button(texts.MAIN, MAIN, icon="main"))
        return row

    # Screens

    async def show(
        self,
        icon: str,
        title: str,
        body: Iterable[Html] = (),
        rows: Sequence[Sequence[Button]] = (),
        *,
        back: str | None = MENU,
        back_data: Mapping[str, Any] | None = None,
    ) -> None:
        """The screen in place of the pressed message, with «Назад» and «Главное меню»."""
        await self.ctx.show(card(icon, title, body), [*rows, self.footer(back, back_data)])

    async def unavailable(self) -> None:
        self.ctx.conversation.finish()
        await self.show("error_heading", texts.UNAVAILABLE_TITLE, [esc(texts.UNAVAILABLE)])

    async def stale(self) -> None:
        await self.show("stale_heading", texts.STALE_TITLE, [esc(texts.STALE)])
