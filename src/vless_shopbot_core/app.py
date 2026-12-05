"""`ShopApp`: one aiogram `Dispatcher` for every bot of the process (plan 3.4).

The app does not know whether it runs standalone or hosted. Its `ContextResolver` tells it
which shop a bot belongs to: standalone resolves its single bot (`StaticResolver`), hosted
resolves bots through `BotDirectory`. Dialog state lives in the aiogram `BaseStorage` passed in.

Updates of one user in one bot are handled one at a time by the `events_isolation` passed in.
The default `SimpleEventIsolation` locks inside one process and never forgets a lock, so it is
for tests and short runs only: standalone passes a Redis isolation, and hosted, where several
API processes take webhooks, must pass one shared by all processes.

Rule for routers added later: no `router.errors()` handler may swallow `TemporaryFailure`.
aiogram runs error handlers of every included router for exceptions of every screen, and the
failure must reach the webhook so that Telegram repeats the update (spec 8.5).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from aiogram import Bot, Dispatcher, Router
from aiogram.fsm.storage.base import BaseEventIsolation, BaseStorage
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import Update
from pydantic import ValidationError

from .bot import Register, ScreenDeps, default_screens
from .conversations import MENU_TTL
from .middleware import BannedHandler, ContextResolver, ShopContext, ShopMiddleware, UpdateContext

log = logging.getLogger(__name__)

__all__ = [
    "ContextResolver",
    "ShopApp",
    "ShopContext",
    "StaticResolver",
    "UpdateContext",
]


class StaticResolver:
    """`ContextResolver` over a fixed map of Telegram bot ids; other bots are not served."""

    def __init__(self, shops: Mapping[int, ShopContext]):
        self._shops = dict(shops)

    async def __call__(self, bot: Bot) -> ShopContext | None:
        return self._shops.get(bot.id)


class ShopApp:
    """The customer bot of the core: middleware, screens and extra routers on one dispatcher."""

    def __init__(
        self,
        resolve: ContextResolver,
        *,
        storage: BaseStorage,
        screens: Sequence[Register] | None = None,
        extra_routers: Sequence[Router] = (),
        menu_ttl: int = MENU_TTL,
        on_banned: BannedHandler | None = None,
        options: Mapping[str, Any] | None = None,
        events_isolation: BaseEventIsolation | None = None,
        strict: bool = False,
    ):
        """`screens` defaults to `bot.default_screens()`. `extra_routers` (standalone admin,
        cabinet login) are tried before the screens and get the same `ctx`. `on_banned` defaults
        to the `banned` view of the screens (row 3.2). `strict` (tests) turns misuse of the
        context, such as a lost callback answer, into an error."""
        self.storage = storage
        self._dispatcher = Dispatcher(
            storage=storage, events_isolation=events_isolation or SimpleEventIsolation()
        )
        deps = ScreenDeps(menu_ttl=menu_ttl, **({"options": options} if options else {}))
        shop = Router(name="shop")
        for register in default_screens() if screens is None else screens:
            register(shop, deps)
        shop.include_router(deps.last)
        if on_banned is None:
            on_banned = deps.views.get("banned")
        self._dispatcher.update.outer_middleware(
            ShopMiddleware(resolve, menu_ttl=menu_ttl, on_banned=on_banned, strict=strict)
        )
        for router in extra_routers:
            self._dispatcher.include_router(router)
        self._dispatcher.include_router(shop)

    @property
    def dispatcher(self) -> Dispatcher:
        return self._dispatcher

    async def feed(self, bot: Bot, update: Update | Mapping[str, Any]) -> Any:
        """Handles one update of `bot`; exceptions other than `DomainError` propagate.

        A raw update that does not parse is dropped, as aiogram's `feed_raw_update` does:
        repeating it would never help.
        """
        if not isinstance(update, Update):
            try:
                update = Update.model_validate(update, context={"bot": bot})
            except ValidationError:
                log.warning("operation=shop_update result=ignored reason=invalid_update")
                return None
        return await self._dispatcher.feed_update(bot, update)

    async def close(self) -> None:
        """Closes the conversation storage."""
        await self._dispatcher.storage.close()
        await self._dispatcher.fsm.events_isolation.close()
