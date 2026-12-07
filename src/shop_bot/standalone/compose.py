"""Standalone build of the core `ShopApp` for the single bot of an installation (plan 3.4, row 3.1).

The core bot is the only bot (row 3.8, owner question Q1 a): the old `BotApplication` path is
gone. The environment variable `SHOPBOT_CORE_APP` is ignored; set to an off value it logs one
fixed warning at start (`operation=startup warning=SHOPBOT_CORE_APP_ignored`).

The bot gets `ShopApp` over `build_backends(ctx)`: the ports of this
installation, one `ShopScope` (`bot_id` "shop") and conversation state in Redis under
`shopbot:<instance>:conversations:<telegram bot id>:...`. Keys of the old bot
(`...:conversations:<user>`) are not read; they expire after their 900 seconds (plan 6.1).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from types import MappingProxyType, SimpleNamespace
from typing import TYPE_CHECKING, Any

from aiogram.fsm.storage.base import BaseStorage, DefaultKeyBuilder, StorageKey
from aiogram.fsm.storage.redis import RedisEventIsolation, RedisStorage
from redis.asyncio.lock import Lock
from redis.exceptions import RedisError

from vless_shopbot_core.app import ShopApp, ShopContext, StaticResolver
from vless_shopbot_core.bot import Register
from vless_shopbot_core.conversations import MENU_TTL
from vless_shopbot_core.errors import TemporaryFailure
from vless_shopbot_core.jobs import run_job
from vless_shopbot_core.middleware import BannedHandler
from vless_shopbot_core.models import ShopScope

from . import backends_of, build_backends
from .context import StandaloneContext
from .outbox import SEND_TIMEOUT

if TYPE_CHECKING:
    from aiogram import Bot, Dispatcher, Router
    from redis.asyncio import Redis as AsyncRedis

log = logging.getLogger(__name__)

__all__ = [
    "FLAG_ENV",
    "ConversationLock",
    "ConversationStorage",
    "StandaloneShop",
    "application_for",
    "compose",
    "context_for",
    "conversation_storage",
    "delivery_for",
    "delivery_loop",
    "standalone_app",
]

JOBS_INTERVAL = 30
"""Seconds between passes of the `core-jobs` task over the due core jobs (row 3.8)."""
DELIVERY_INTERVAL = 5
"""Seconds between rounds of the delivery task: outbox rows and device alerts (row 3.7)."""
DELIVERY_BUDGET = 45
"""Seconds one round plans for: it sends only while one send timeout is left (row 3.7)."""
ALERTS_SHARE = 1 / 3
"""Part of the budget device alerts get first; the outbox takes the rest, unused time included."""
DELIVERY_TIMEOUT = 60
"""A backstop past the budget for a round that hangs outside a send (the database)."""
OUTBOX_PER_ROUND, ALERTS_PER_ROUND = 20, 10

FLAG_ENV = "SHOPBOT_CORE_APP"
"""The former switch of the core bot, ignored since row 3.8 (Q1 a): an off value only warns."""
_ON = frozenset({"1", "true", "yes", "on"})


def _warn_if_switched_off(env: Mapping[str, str] | None) -> None:
    """One fixed line when the old switch asks for the removed app; the value is not logged."""
    value = (os.environ if env is None else env).get(FLAG_ENV, "").strip().lower()
    if value and value not in _ON:
        log.warning("operation=startup warning=SHOPBOT_CORE_APP_ignored")


@contextmanager
def _redis_errors() -> Iterator[None]:
    """A Redis outage is temporary: the update escapes with `TemporaryFailure` and is repeated."""
    try:
        yield
    except RedisError as error:
        raise TemporaryFailure("conversation state unavailable") from error


class ConversationStorage(RedisStorage):
    """`RedisStorage` whose outages are `TemporaryFailure`, with a Redis lock per user."""

    async def set_state(self, key: StorageKey, state: Any = None) -> None:
        with _redis_errors():
            await super().set_state(key, state)

    async def get_state(self, key: StorageKey) -> str | None:
        with _redis_errors():
            return await super().get_state(key)

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        with _redis_errors():
            await super().set_data(key, data)

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        with _redis_errors():
            return await super().get_data(key)

    def create_isolation(self, **kwargs: Any) -> ConversationLock:
        return ConversationLock(redis=self.redis, key_builder=self.key_builder, **kwargs)


class ConversationLock(RedisEventIsolation):
    """Serializes the updates of one user across processes; an outage is `TemporaryFailure`.

    Only taking the lock is converted: errors of the update inside it pass unchanged. A lock that
    cannot be released expires by its timeout.
    """

    @asynccontextmanager
    async def lock(self, key: StorageKey) -> AsyncIterator[None]:
        lock = self.redis.lock(
            name=self.key_builder.build(key, "lock"), **self.lock_kwargs, lock_class=Lock
        )
        with _redis_errors():
            if not await lock.acquire():
                raise TemporaryFailure("conversation lock is busy")
        try:
            yield
        finally:
            try:
                await lock.release()
            except RedisError as error:
                log.warning(
                    "operation=conversation_lock release=failed error_type=%s", type(error).__name__
                )


def conversation_storage(redis: AsyncRedis, ctx: StandaloneContext) -> ConversationStorage:
    """Redis storage of dialog state; keys carry the installation and the Telegram bot id."""
    return ConversationStorage(
        redis,
        key_builder=DefaultKeyBuilder(prefix=f"{ctx.redis_prefix}conversations", with_bot_id=True),
        state_ttl=MENU_TTL,
        data_ttl=MENU_TTL,
    )


def compose(
    ctx: StandaloneContext,
    *,
    storage: BaseStorage,
    screens: Sequence[Register] | None = None,
    extra_routers: Sequence[Router] = (),
    on_banned: BannedHandler | None = None,
    options: Mapping[str, Any] | None = None,
) -> ShopApp:
    """`ShopApp` serving only the installation's bot (`ctx.scope.tg_bot_id`).

    With a Redis storage the updates of one user are serialized by a Redis lock next to the
    state (`RedisEventIsolation`); its keys expire, so no lock outlives its update.
    """
    shop = ShopContext(scope=ctx.scope, backends=build_backends(ctx))
    isolation = storage.create_isolation() if isinstance(storage, RedisStorage) else None
    return ShopApp(
        StaticResolver({ctx.scope.tg_bot_id: shop}),
        storage=storage,
        screens=screens,
        extra_routers=extra_routers,
        on_banned=on_banned,
        options=options,
        events_isolation=isolation,
    )


@dataclass(frozen=True)
class AppParts:
    """What standalone adds to the core screens: `ShopApp(screens=..., extra_routers=...,
    options=...)`."""

    screens: tuple[Register, ...]
    extra_routers: tuple[Router, ...]
    options: Mapping[str, Any]


def standalone_app(ctx: StandaloneContext, runtime: Any = None) -> AppParts:
    """The core screens plus the standalone parts of row 3.7.

    The cabinet login router (`cabinet.py`) needs the runtime's `Accounts`.

    The admin entry of the main menu and the `start.staff` option read the admin list on every
    update. The admin router needs the runtime's `BotAdmin` (`runtime.console`); without a
    runtime (the screen stand) there is none, and nobody on the stand is an admin.
    """
    from vless_shopbot_core.bot import default_screens
    from vless_shopbot_core.bot.start import STAFF_OPTION

    from .cabinet import cabinet_router
    from .support import SupportInbox
    from .telegram_admin.access import admin_ids, staff
    from .telegram_admin.router import admin_router, register_menu
    from .telegram_admin.utm import utm_router

    read = admin_ids(ctx)
    console = getattr(runtime, "console", None)
    web = getattr(getattr(runtime, "settings", None), "webhook_base_url", None)
    secret = getattr(getattr(runtime, "settings", None), "secret_key", None)
    admin = getattr(runtime, "admin", None)
    routers = (
        (utm_router(console), admin_router(console, read, web, secret, admin, SupportInbox(ctx)))
        if console is not None
        else ()
    )
    if runtime is not None:
        routers = (cabinet_router(getattr(runtime, "accounts", None)), *routers)
    return AppParts(
        screens=(*default_screens(), register_menu),
        extra_routers=routers,
        options=MappingProxyType({STAFF_OPTION: staff(read)}),
    )


def context_for(runtime: Any, bot: Bot, env: Mapping[str, str] | None = None) -> StandaloneContext:
    """`StandaloneContext` of the running installation (`shop_bot.port.runtime.Runtime`).

    The ports share the runtime's engine `Commerce` (panel, runtime policy, scope) as
    `ctx.extra["store.commerce"]`, as the store, payments and panel modules expect.
    """
    from shop_bot.core.config import process_env

    from .outbox import OWNER_KEY
    from .panel import bot_code_in
    from .store import COMMERCE_KEY

    with runtime.db.transaction() as session:
        code = bot_code_in(session)
    scope = ShopScope(
        shop_id=str(runtime.instance_id), bot_id="shop", bot_code=code, tg_bot_id=bot.id
    )
    return StandaloneContext(
        db=runtime.db,
        scope=scope,
        redis=runtime.redis,
        env=process_env() if env is None else env,
        bot=bot,
        extra={
            COMMERCE_KEY: runtime.commerce,
            OWNER_KEY: getattr(getattr(runtime, "settings", None), "owner_id", None),
        },
    )


class StandaloneShop:
    """The core bot in the shape `BotController` expects of an application.

    `dispatcher` receives the updates, `conversations.redis` is closed when the bot stops.
    Owner alerts are not delivered here: the delivery task of `delivery_for` sends them with
    the outbox (row 3.7). `run_due_jobs` runs the due core jobs (`payment_check`,
    `stars_scan`, `stars_refund`); the `core-jobs` task of `BotController` calls it every
    `JOBS_INTERVAL` seconds.
    """

    def __init__(self, app: ShopApp, redis: AsyncRedis, ctx: StandaloneContext):
        self.app = app
        self.ctx = ctx
        self.conversations = SimpleNamespace(redis=redis)

    @property
    def dispatcher(self) -> Dispatcher:
        return self.app.dispatcher

    async def run_due_jobs(self, limit: int = 20) -> int:
        """Runs the due jobs of `StandaloneJobs` through the core's `run_job`."""
        backends = backends_of(self.ctx)
        scope = self.ctx.scope
        jobs = self.ctx.port("jobs")
        return await jobs.run_due(lambda job: run_job(backends, scope, job), limit)


def application_for(
    runtime: Any,
    bot: Bot,
    *,
    env: Mapping[str, str] | None = None,
    redis: AsyncRedis | None = None,
) -> StandaloneShop:
    """The core bot of the installation, whatever `SHOPBOT_CORE_APP` says (row 3.8).

    `redis` replaces the asyncio Redis client made from the runtime's `redis_url` (tests).
    """
    _warn_if_switched_off(env)
    from redis.asyncio import Redis

    from shop_bot.standalone.safety import GuardedSession, ProductionBotSafety
    from shop_bot.standalone.settings import live_channel

    safety = ProductionBotSafety(runtime.policy, live_channel(runtime.db))
    safety.validate(bot.token)
    if not isinstance(bot.session, GuardedSession):
        bot.session = GuardedSession(bot.session, safety)
    ctx = context_for(runtime, bot, env)
    parts = standalone_app(ctx, runtime)
    made = redis is None
    if redis is None:
        redis = Redis.from_url(
            runtime.settings.redis_url, socket_timeout=5, socket_connect_timeout=5
        )
    try:
        app = compose(
            ctx,
            storage=conversation_storage(redis, ctx),
            screens=parts.screens,
            extra_routers=parts.extra_routers,
            options=parts.options,
        )
    except BaseException:
        if made:
            _close_later(redis)
        raise
    return StandaloneShop(app, redis, ctx)


_CLOSING: set[asyncio.Task] = set()
"""Closes scheduled by `_close_later`, kept until done so they are not collected mid-way."""


def _close_later(redis: AsyncRedis) -> None:
    """Closes a client this module made for a bot whose build failed (review of 9ca1182).

    `application_for` is synchronous: inside a running loop the close is a task, outside one
    it runs at once.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(redis.aclose())
        return
    task = loop.create_task(redis.aclose())
    _CLOSING.add(task)
    task.add_done_callback(_CLOSING.discard)


class Delivery:
    """One round of the delivery task: the owner's device alerts, then due outbox rows.

    A round has a budget and never stops mid-send: each sender claims only what fits the time
    left. Alerts go first, within their share of the budget: they are few, they are about the
    owner's security, and a backlog of customer messages must not hold them back; the share
    caps them, so a backlog of alerts never takes the outbox's time.
    """

    def __init__(
        self,
        outbox: Any,
        alerts: Any = None,
        *,
        budget: float = DELIVERY_BUDGET,
        send_timeout: float = SEND_TIMEOUT,
        alerts_share: float = ALERTS_SHARE,
    ):
        self.outbox, self.alerts = outbox, alerts
        self.budget, self.send_timeout, self.alerts_share = budget, send_timeout, alerts_share

    async def round(self) -> int:
        start = time.monotonic()
        sent = 0
        if self.alerts is not None:
            share = max(self.send_timeout, self.budget * self.alerts_share)
            sent += await self.alerts.deliver(
                ALERTS_PER_ROUND, deadline=start + share, send_timeout=self.send_timeout
            )
        sent += await self.outbox.deliver_due(
            OUTBOX_PER_ROUND, deadline=start + self.budget, send_timeout=self.send_timeout
        )
        return sent


def delivery_for(runtime: Any, bot: Bot, application: StandaloneShop) -> Delivery:
    """The delivery of the running shop bot: outbox rows (ticket answers, withdrawal decisions,
    owner events) and the owner's device alerts (rows 3.7, 3.8)."""
    from .telegram_admin.alerts import DeviceAlerts

    alerts = DeviceAlerts(
        runtime.console, runtime.commerce, bot, getattr(runtime.settings, "owner_id", None)
    )
    return Delivery(application.ctx.port("outbox"), alerts)


async def delivery_loop(
    delivery: Delivery, *, interval: float | None = None, timeout: float | None = None
) -> None:
    """Runs `delivery.round()` forever: each round under a timeout, a failure only logged."""
    while True:
        try:
            await asyncio.wait_for(
                delivery.round(), DELIVERY_TIMEOUT if timeout is None else timeout
            )
        except Exception as error:
            log.error("operation=outbox_delivery error_type=%s", type(error).__name__)
        await asyncio.sleep(DELIVERY_INTERVAL if interval is None else interval)
