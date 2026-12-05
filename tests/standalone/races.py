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
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.pool import NullPool

__all__ = ["Outcome", "Overlap", "race", "race_sync"]

_RACER: ContextVar[str | None] = ContextVar("racer", default=None)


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


class Overlap:
    """Proves that racers are inside the database at the same moment, and orders them.

    A barrier only starts the racers together; a lock taken early, or one user's updates handled
    one at a time, can still run them one after another. Here every racer has a name
    (`racer`), and each statement it sends records its Postgres backend. A patched function
    calls `hold()` inside the racer's transaction: it returns only once every racer named in
    `waits[name]` is held too or waits on a lock in Postgres (`pg_stat_activity`). So the
    transactions are open at once, and only the database decides between them. If they never
    overlap, `hold` fails the test.

        with Overlap(engine, {"a": ("b",), "b": ("a",)}) as overlap:
            monkeypatch.setattr(module, "charge_in", overlap.before(module.charge_in))
            await race(overlap.racer("a", pay_a), overlap.racer("b", pay_b))

    `racer(name, call, after=other)` starts the call only once `other` is held, which fixes
    the order in which racers reach their critical sections.
    """

    def __init__(self, engine: Engine, waits: Mapping[str, Iterable[str]], timeout: float = 10.0):
        self.engine = engine
        self.waits = {name: tuple(others) for name, others in waits.items()}
        self.timeout = timeout
        names = set(self.waits).union(*self.waits.values())
        self.held = {name: threading.Event() for name in names}
        self.pids: dict[str, int] = {}
        # The racer that sent the latest statement on each backend: pooled connections change
        # hands, so a backend waiting on a lock counts only for the racer still using it.
        self.owners: dict[int, str] = {}
        self._probe = create_engine(engine.url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
        self._probe_lock = threading.Lock()
        self._connection: Any = None

    def __enter__(self) -> Overlap:
        event.listen(self.engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *exc: object) -> None:
        event.remove(self.engine, "before_cursor_execute", self._record)
        if self._connection is not None:
            self._connection.close()
        self._probe.dispose()

    def racer(
        self, name: str, call: Callable[[], Awaitable[Any]], after: str | None = None
    ) -> Callable[[], Awaitable[Any]]:
        """The racer `name` for `race`: `call` runs under this name, after `after` is held."""

        async def run() -> Any:
            _RACER.set(name)
            if after is not None and not self.held[after].wait(self.timeout):
                raise AssertionError(f"{after} never reached its critical section")
            return await call()

        return run

    def before(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        """`fn` that holds its racer before it runs."""

        def call(*args: Any, **kwargs: Any) -> Any:
            self.hold()
            return fn(*args, **kwargs)

        return call

    def after(self, fn: Callable[..., Any]) -> Callable[..., Any]:
        """`fn` that holds its racer after it ran, inside the same transaction."""

        def call(*args: Any, **kwargs: Any) -> Any:
            result = fn(*args, **kwargs)
            self.hold()
            return result

        return call

    def hold(self) -> None:
        """Waits inside the current racer's transaction for the racers it waits for."""
        name = _RACER.get()
        if name is None or name not in self.waits or self.held[name].is_set():
            return
        self.held[name].set()
        pending = set(self.waits[name])
        deadline = time.monotonic() + self.timeout
        while True:
            pending = {other for other in pending if not self._there(other)}
            if not pending:
                return
            if time.monotonic() > deadline:
                raise AssertionError(f"{name} held, but {sorted(pending)} never overlapped it")
            time.sleep(0.005)

    def _there(self, name: str) -> bool:
        """Whether racer `name` is held or its backend waits on a lock in Postgres."""
        if self.held[name].is_set():
            return True
        pid = self.pids.get(name)
        if pid is None or self.owners.get(pid) != name:
            return False
        with self._probe_lock:
            if self._connection is None:
                self._connection = self._probe.connect()
            waiting = self._connection.scalar(
                text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
                {"pid": pid},
            )
        return waiting == "Lock"

    def _record(self, conn: Any, *args: Any) -> None:
        name = _RACER.get()
        if name is not None:
            pid = conn.connection.dbapi_connection.info.backend_pid
            self.pids[name] = pid
            self.owners[pid] = name
