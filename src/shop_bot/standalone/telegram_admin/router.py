"""The admin router and the admin entry of the main menu (row 3.7, skeleton).

The router goes into `ShopApp` as an extra router, before the shop screens, so the channel gate
of the shop does not apply to it. Every handler is behind `IsAdmin`, and every backend call
runs `BotAdmin.authorize_admin` on the server with `ctx.customer.id` as the actor, never with a
value from the callback. The sections of the old admin move in later commits of the row.
"""

from __future__ import annotations

from typing import Any

from aiogram import Router

from vless_shopbot_core.bot import ScreenDeps
from vless_shopbot_core.bot.menu import MenuEntry, MenuFacts
from vless_shopbot_core.middleware import UpdateContext
from vless_shopbot_core.models import Button

from . import broadcasts, flow, gift, moderation, promos, tickets, users, utm
from .access import AdminIds, IsAdmin

ADMIN = "admin"
"""Menu action of «Админ-панель»; the stable `a:adm.menu` opens the same screen."""
STABLE_MENU = flow.STABLE_MENU
ADMIN_ORDER = 100
"""After every customer section of the main menu, as in the old bot."""


def _menu_button(ctx: UpdateContext, facts: MenuFacts) -> Button | None:
    return ctx.button("⚙️ Админ-панель", ADMIN) if facts.staff else None


def register_menu(router: Router, deps: ScreenDeps) -> None:
    """Adds «Админ-панель» to the main menu for staff (`MenuFacts.staff`)."""
    deps.menu.add(MenuEntry(ADMIN, ADMIN_ORDER, _menu_button))


def admin_router(
    console: Any,
    read: AdminIds,
    web: str | None = None,
    secret: str | None = None,
    admin: Any = None,
    inbox: Any = None,
) -> Router:
    """Admin screens over `BotAdmin`, only for users in the admin list now.

    `web` is the web panel's base URL for the link buttons (settings, tariffs, messages);
    `secret` checks the signed `hw1:` buttons of the owner's notices; `admin` is the
    standalone `Admin` (promo codes) and `inbox` the `SupportInbox` (tickets); their calls are
    checked with `authorize_admin` first.
    """
    router = Router(name="standalone.admin")
    # A root filter on every update type (review of 83188d5): aiogram checks it before the
    # handlers of the observer and before every sub-router, so a text input or an edited message
    # added later is guarded too. The admin list is read once per update (`admin_ids`).
    guard = IsAdmin(read)
    for name, observer in router.observers.items():
        if name != "error":
            observer.filter(guard)

    flow.register(router, console, flow.web_base(web))
    open_user = users.register(router, console, (moderation.card_buttons, gift.card_buttons))
    gift.register(router, console)
    moderation.register(router, console, open_user, secret)
    promos.register(router, console, admin)
    broadcasts.register(router, console)
    utm.register(router, console)
    tickets.register(router, console, inbox, flow.web_base(web))
    return router
