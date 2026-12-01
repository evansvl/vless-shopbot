"""Two calls at the same moment on separate database connections (plan 7.1, 7.2).

For the races the owner asked for: two webhooks of one payment at once, a balance payment and
a topup at once, two trial requests from one update. Each call runs in its own thread, and all
threads pass a barrier before calling, so their transactions overlap in Postgres. An async call
gets its own event loop in its thread: a port that blocks the loop still races, and its
`ctx.run` work takes its own pooled connection. Objects bound to one event loop (an aiogram
session, `redis.asyncio`) must not be shared between the racers.

    outcomes = await race(
        lambda: b.balance.pay(s, c.id, quote.id, key(s)),
        lambda: b.balance.topup(s, c.id, request),
    )
    assert sum(o.ok for o in outcomes) == 1
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

__all__ = ["Outcome", "race", "race_sync"]


@dataclass(frozen=True)
class Outcome:
    """The result of one racer: its return value or the exception it raised."""

    value: Any = None
    error: BaseException | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    def unwrap(self) -> Any:
        """The value, or the racer's exception raised again."""
        if self.error is not None:
            raise self.error
        return self.value


def race_sync(*calls: Callable[[], Any], timeout: float = 30.0) -> list[Outcome]:
    """Runs blocking calls in parallel threads released by one barrier; outcomes in call order."""
    if len(calls) < 2:
        raise ValueError("a race needs at least two calls")
    barrier = threading.Barrier(len(calls))

    def start(call: Callable[[], Any]) -> Any:
        barrier.wait(timeout)
        return call()

    with ThreadPoolExecutor(len(calls), thread_name_prefix="race") as pool:
        futures = [pool.submit(start, call) for call in calls]
        outcomes = []
        for future in futures:
            try:
                outcomes.append(Outcome(value=future.result(timeout)))
            except Exception as error:
                outcomes.append(Outcome(error=error))
    return outcomes


async def race(*calls: Callable[[], Awaitable[Any]], timeout: float = 30.0) -> list[Outcome]:
    """Runs coroutine factories in parallel threads, each on its own event loop."""

    def blocking(factory: Callable[[], Awaitable[Any]]) -> Callable[[], Any]:
        async def main() -> Any:
            return await factory()

        return lambda: asyncio.run(main())

    return await asyncio.to_thread(race_sync, *(blocking(call) for call in calls), timeout=timeout)
