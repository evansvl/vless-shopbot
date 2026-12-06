"""The admin router and the admin entry of the main menu (row 3.7, skeleton).

The router goes into `ShopApp` as an extra router, before the shop screens, so the channel gate
of the shop does not apply to it. Every handler is behind `IsAdmin`, and every backend call
runs `BotAdmin.authorize_admin` on the server with `ctx.customer.id` as the actor, never with a
value from the callback. The sections of the old admin move in later commits of the row.
"""

from __future__ import annotations

import asyncio
import html
from typing import Any

from aiogram import Router
from aiogram.types import CallbackQuery

from vless_shopbot_core.bot import ScreenDeps
from vless_shopbot_core.bot.menu import MenuEntry, MenuFacts
from vless_shopbot_core.conversations import OnAction, OnStable
from vless_shopbot_core.look import label
from vless_shopbot_core.middleware import UpdateContext
from vless_shopbot_core.models import Button

from .access import AdminIds, IsAdmin

ADMIN = "admin"
"""Menu action of «Админ-панель»; the stable `a:adm.menu` opens the same screen."""
STABLE_MENU = "adm.menu"
ADMIN_ORDER = 100
"""After every customer section of the main menu, as in the old bot."""

_ROLES = {"owner": "владелец", "admin": "администратор"}


def _menu_button(ctx: UpdateContext, facts: MenuFacts) -> Button | None:
    return ctx.button("⚙️ Админ-панель", ADMIN) if facts.staff else None


def register_menu(router: Router, deps: ScreenDeps) -> None:
    """Adds «Админ-панель» to the main menu for staff (`MenuFacts.staff`)."""
    deps.menu.add(MenuEntry(ADMIN, ADMIN_ORDER, _menu_button))


def admin_router(console: Any, read: AdminIds) -> Router:
    """Admin screens over `BotAdmin`, only for users in the admin list now."""
    router = Router(name="standalone.admin")
    # Callbacks only for now. A message handler must add `router.message.filter(IsAdmin(read))`:
    # a filter without handlers would read the admin list for every message (review of 010d612).
    router.callback_query.filter(IsAdmin(read))

    async def show_menu(query: CallbackQuery, ctx: UpdateContext) -> None:
        assert ctx.customer is not None  # IsAdmin
        info = await asyncio.to_thread(console.capabilities, ctx.customer.id)
        role = _ROLES.get(str(info.get("staff_role")), "администратор")
        text = (
            f"<b>🛠 Админ-панель</b>\n\nРоль: {html.escape(role)}\n\n"
            "Разделы админки в боте появятся в следующих версиях. Пока управляйте "
            "магазином в веб-панели."
        )
        await ctx.show(text, [[ctx.button(label("main", "Главное меню"), "main")]])

    router.callback_query.register(show_menu, OnAction(ADMIN))
    router.callback_query.register(show_menu, OnStable(STABLE_MENU))
    return router
