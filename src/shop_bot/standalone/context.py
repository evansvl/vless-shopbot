"""What every standalone port implementation is built from (plan 3.3, row 2.x).

One `StandaloneContext` describes one installation: its Postgres database, Redis, environment,
clock, the `ShopScope` of its single shop and the HTTP transports of the panel and payment
providers. `shop_bot.standalone.build_backends` passes it to the `make(ctx)` factory of every
module; the modules keep it and read what they need at call time.

Ports are async, the storage of `vless_shopbot_infrastructure` is synchronous SQLAlchemy. A port runs
its database work with `await ctx.run(fn, ...)` in a worker thread, inside `ctx.transaction()`
there, so the event loop never waits on Postgres and two concurrent calls use two connections.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from vless_shopbot_core.models import LoadedSettings, ShopScope

if TYPE_CHECKING:
    import httpx
    from aiogram import Bot
    from redis import Redis
    from sqlalchemy.orm import Session

    from vless_shopbot_core.ports import Clock
    from vless_shopbot_infrastructure.db import Database

__all__ = ["SystemClock", "StandaloneContext"]

P = ParamSpec("P")
T = TypeVar("T")


class SystemClock:
    """`Clock` of a real installation: the system time in UTC."""

    def now(self) -> datetime:
        return datetime.now(UTC)


@dataclass(eq=False)
class StandaloneContext:
    """Everything the standalone ports of one installation share.

    Fields are fixed for the parallel rows 2.1–2.6; a module that needs to share something
    else with another module puts it in `extra` under a key prefixed with its own name
    (for example `extra["panel.client"]`).
    """

    db: Database
    """`vless_shopbot_infrastructure.db.Database`: `.engine`, `.sessions` and `.transaction()`."""

    scope: ShopScope
    """The one shop of the installation: `shop_id` is the `application_instance` id,
    `bot_id` is "shop" (plan 3.3, `models.ShopScope`)."""

    clock: Clock = field(default_factory=SystemClock)
    """The `Clock` port of `Backends`; tests pass a clock they can move."""

    redis: Redis | None = None
    """Synchronous Redis client (`redis.Redis`, `fakeredis.FakeRedis` in tests); keys start
    with `redis_prefix`."""

    redis_prefix: str = ""
    """Defaults to `shopbot:<shop_id>:`, the prefix the installation already uses."""

    env: Mapping[str, str] = field(default_factory=lambda: os.environ)
    """Environment of the process: env values win over stored settings (plan 2.4, 6.2)."""

    panel_transport: httpx.BaseTransport | None = None
    """Transport for the Remnawave HTTP client; None means the real network."""

    provider_transport: httpx.AsyncBaseTransport | None = None
    """Transport for the payment providers' HTTP clients; None means the real network."""

    bot: Bot | None = None
    """The aiogram `Bot` of the shop for sending (stars invoices, outbox); None in tests
    that do not reach Telegram."""

    secrets_key: str | None = None
    """`SHOPBOT_SECRETS_KEY` that encrypts payout details (row 2.6, plan 10.10)."""

    extra: dict[str, Any] = field(default_factory=dict)
    """Objects modules share with each other, keyed `<module>.<name>`."""

    ports: dict[str, object] = field(default_factory=dict)
    """Ports built by `build_backends`, by `Backends` field name plus "settings_editor"."""

    def __post_init__(self) -> None:
        if not self.redis_prefix:
            self.redis_prefix = f"shopbot:{self.scope.shop_id}:"

    def port(self, name: str) -> Any:
        """A port of this installation by its `Backends` field name, for calls between modules.

        Resolve it at call time, not in `make`: modules are built one after another.
        """
        try:
            return self.ports[name]
        except KeyError:
            raise LookupError(f"standalone port {name!r} is not built yet") from None

    async def settings(self) -> LoadedSettings:
        """Current settings of the shop through the `SettingsSource` port (row 2.1)."""
        return await self.port("settings").load(self.scope)

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        """A database transaction; joins the one this context already opened in this thread.

        Joining lets one module call another module's helper inside its own transaction, so a
        port operation that spans modules stays one atomic write.
        """
        from vless_shopbot_infrastructure.db import active_transaction

        current = active_transaction.get()
        if current is not None and current[0] is self.db:
            yield current[1]
            return
        with self.db.transaction() as session:
            yield session

    async def run(self, fn: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
        """Runs blocking database or HTTP work in a worker thread and returns its result."""
        return await asyncio.to_thread(fn, *args, **kwargs)
