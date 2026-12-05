"""Screens of the customer bot, one module per area (plan 4, rows 3.2-3.12).

A screen module exposes one function:

    def register(router: Router, deps: ScreenDeps) -> None

It adds its handlers to `router` (directly or through its own child `Router`). A handler takes
the event and the update context by name, for example

    async def show_menu(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None

and routes with `OnAction("menu")` for menu buttons, `OnStable("renew", owner="subscription")`
for stable buttons (the core checks the id belongs to the user and passes the record as
`subject`), `Expecting("promo_code")` for awaited text and the usual aiogram filters for
commands. Both button filters answer the button before the handler runs; a screen that answers
with a text or an alert passes `answers=True` and calls `ctx.answer(...)` itself. Handlers read and write through `ctx.backends` with
`ctx.scope`, render texts with `ctx.texts`, show screens with `ctx.show` / `ctx.send`, make
buttons with `ctx.button` / `ctx.stable_button` / `ctx.link_button` and pass
`ctx.request_key(step)` to port methods that create or spend something.

A module joins the bot when its name is added to `SCREEN_MODULES`, in the order its handlers
should be tried.
"""

from __future__ import annotations

import importlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from aiogram import Router

from ..conversations import MENU_TTL, Action, Expecting, OnAction, OnStable
from ..middleware import UpdateContext
from .menu import MainMenu

__all__ = [
    "SCREEN_MODULES",
    "Action",
    "Expecting",
    "OnAction",
    "OnStable",
    "Register",
    "ScreenDeps",
    "UpdateContext",
    "default_screens",
]


@dataclass(frozen=True)
class ScreenDeps:
    """What screens share for the whole process; everything per shop comes in `ctx`."""

    menu_ttl: int = MENU_TTL
    options: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    """Process-wide switches a later row may need, keyed `<module>.<name>`."""
    menu: MainMenu = field(default_factory=MainMenu)
    """Buttons of the main menu; a module adds its section in `register` (`bot.menu`)."""
    views: dict[str, Callable[..., Awaitable[Any]]] = field(default_factory=dict)
    """Screens a module lets other modules open, by name: `main` (`await view(ctx)`, row 3.2),
    `banned` (the ban screen, `ShopApp` answers a banned customer with it), `subscription`
    (`await view(ctx, subscription)`, row 3.3)."""
    last: Router = field(default_factory=lambda: Router(name="shop.last"))
    """Handlers tried after every screen: a button or message no screen takes (row 3.2)."""


Register = Callable[[Router, ScreenDeps], None]
"""The `register` function of a screen module."""

SCREEN_MODULES: tuple[str, ...] = (
    "start",
    "subscriptions",
    "purchase",
    "payments",
    "balance",
    "support",
    "info",
    "promo",
    "referrals",
)
"""Screen modules of this package in routing order; rows 3.2-3.12 add theirs."""


def default_screens() -> tuple[Register, ...]:
    """`register` of every module in `SCREEN_MODULES`."""
    return tuple(importlib.import_module(f"{__name__}.{name}").register for name in SCREEN_MODULES)
