"""`contracts.Harness` for the standalone ports on Postgres (plan 7.2, `standalone`).

One installation serves one shop. `new_shop` therefore makes a new installation: a fresh
database cloned from the migrated template, its own `application_instance`, `StandaloneContext`,
fake Remnawave, fake providers and fake Redis. Shops share only the clock. Contracts with two
shops run as two installations; their isolation checks hold because the data lives in separate
databases, and customer ids (`v5_accounts.id`, the only integer key) start at a different
range in each shop so an id of one shop is never an id in another.

What a harness hook does depends on the storage of one area, so each hook is delegated to
`hooks/<area>.py`, written together with that area's module (rows 2.1–2.6, 3.6a). A hook that is
not written yet raises `NotApplicable`; a port that is not written yet raises
`NotYetImplemented`. `fail_next` is generic: the ports the contracts get are wrapped, and the
named method raises `TemporaryFailure` before reaching the implementation.
"""

from __future__ import annotations

import base64
import functools
import inspect
import os
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import fakeredis
import httpx
from sqlalchemy import text

from shop_bot.standalone import StandaloneContext, build_backends
from vless_shopbot_core.errors import TemporaryFailure
from vless_shopbot_core.models import JobRequest, Promo, ShopScope
from vless_shopbot_core.operations import OperationRecord, OperationsQueue
from vless_shopbot_core.ports import Backends, SettingsEditor
from vless_shopbot_core.testing.contracts import Sent
from vless_shopbot_infrastructure.db import Database, Setting

from .databases import Postgres
from .fakes import ProviderServer, RemoteServer
from .hooks import (
    balance,
    jobs,
    outbox,
    panel,
    payments,
    referrals,
    retention,
    settings,
    store,
    support,
)

ACCOUNT_ID_RANGE = 1_000_000_000
"""Customer ids of shop n start at n * ACCOUNT_ID_RANGE."""

SEED_ORDER = (settings, store, payments, panel, outbox, jobs, balance, referrals, support)
"""`seed(shop)` of each area runs in this order when a shop is created."""


class ManualClock:
    """`Clock` that moves only when the test says so; starts at the current second."""

    def __init__(self, start: datetime | None = None):
        self._now = start or datetime.now(UTC).replace(microsecond=0)

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now += delta


@dataclass(eq=False)
class Shop:
    """One standard shop: a database, its context and the fakes around it."""

    number: int
    scope: ShopScope
    database: str
    ctx: StandaloneContext
    remnawave: RemoteServer
    providers: ProviderServer
    failures: set[str] = field(default_factory=set)
    """Port method names whose next call raises `TemporaryFailure` (`fail_next`)."""
    built: Backends | None = None
    """The `Backends` as contracts get them, built on the first `backends` call."""

    @property
    def db(self) -> Database:
        return self.ctx.db


class StandaloneHarness:
    """`vless_shopbot_core.testing.contracts.Harness` over `shop_bot.standalone`."""

    def __init__(self, postgres: Postgres, clock: ManualClock | None = None):
        self.postgres = postgres
        self.clock = clock or ManualClock()
        self.shops: dict[str, Shop] = {}

    # --- shops ------------------------------------------------------------------------------

    async def new_shop(self) -> ShopScope:
        number = len(self.shops) + 1
        url = self.postgres.create(f"s{number}")
        db = Database(url)
        instance = str(uuid4())
        with db.transaction() as session:
            session.add(
                Setting(
                    key="application_instance", value={"id": instance, "source": "contract-harness"}
                )
            )
            session.execute(
                text("SELECT setval(pg_get_serial_sequence('v5_accounts', 'id'), :start, false)"),
                {"start": number * ACCOUNT_ID_RANGE},
            )
        scope = ShopScope(
            shop_id=instance,
            bot_id="shop",
            bot_code=f"std{number:03d}",
            tg_bot_id=7_100_000_000 + number,
        )
        remnawave, providers = RemoteServer(), ProviderServer()
        ctx = StandaloneContext(
            db=db,
            scope=scope,
            clock=self.clock,
            redis=fakeredis.FakeRedis(),
            env={},
            panel_transport=httpx.MockTransport(remnawave.handle),
            provider_transport=providers.transport(),
            secrets_key=base64.b64encode(os.urandom(32)).decode(),
        )
        shop = Shop(number, scope, url.database or "", ctx, remnawave, providers)
        self.shops[scope.shop_id] = shop
        for area in SEED_ORDER:
            await area.seed(shop)
        return scope

    def shop(self, s: ShopScope) -> Shop:
        try:
            shop = self.shops[s.shop_id]
        except KeyError:
            raise LookupError(f"no shop {s.shop_id} in this harness") from None
        if shop.scope != s:
            raise LookupError(f"scope {s} does not match shop {shop.scope}")
        return shop

    def close(self) -> None:
        """Closes the connections and drops the databases of every shop."""
        for shop in self.shops.values():
            shop.db.engine.dispose()
            self.postgres.drop(shop.database)
        self.shops.clear()

    # --- ports --------------------------------------------------------------------------------

    def backends(self, s: ShopScope) -> Backends:
        shop = self.shop(s)
        if shop.built is None:
            raw = build_backends(shop.ctx)
            wrapped = {
                item.name: _wrap(getattr(raw, item.name), shop, item.name) for item in fields(raw)
            }
            shop.built = Backends(**wrapped)
        return shop.built

    def settings_editor(self, s: ShopScope) -> SettingsEditor | None:
        shop = self.shop(s)
        self.backends(s)
        return _wrap(shop.ctx.ports["settings_editor"], shop, "settings_editor")

    def directory(self) -> None:
        return None  # one bot per installation

    def operations(self, s: ShopScope) -> OperationsQueue | None:
        return jobs.operations(self.shop(s))

    # --- generic hooks ------------------------------------------------------------------------

    async def advance(self, delta: timedelta) -> None:
        self.clock.advance(delta)

    async def fail_next(self, s: ShopScope, method: str) -> None:
        self.shop(s).failures.add(method)

    # --- hooks delegated to the areas -----------------------------------------------------------

    async def store_raw_setting(self, s: ShopScope, path: str, value: object) -> None:
        await settings.store_raw_setting(self.shop(s), path, value)

    async def close_sales(self, s: ShopScope) -> None:
        await store.close_sales(self.shop(s))

    async def deactivate_bot(self, s: ShopScope) -> None:
        await store.deactivate_bot(self.shop(s))

    async def add_promo(self, s: ShopScope, promo: Promo) -> None:
        await store.add_promo(self.shop(s), promo)

    async def reassign_subscription(
        self, s: ShopScope, subscription_id: str, customer_id: str
    ) -> None:
        await store.reassign_subscription(self.shop(s), subscription_id, customer_id)

    async def lift_device_limit(self, s: ShopScope, subscription_id: str) -> None:
        await store.lift_device_limit(self.shop(s), subscription_id)

    def hold_states(self) -> tuple[str, ...]:
        return retention.STATES

    async def hold_subscription(self, s: ShopScope, subscription_id: str, state: str) -> None:
        await retention.hold_subscription(self.shop(s), subscription_id, state)

    async def open_rotation(self, s: ShopScope, subscription_id: str, review: bool) -> None:
        await retention.open_rotation(self.shop(s), subscription_id, review)

    async def provider_paid(self, s: ShopScope, payment_id: str) -> None:
        await payments.provider_paid(self.shop(s), payment_id)

    async def provider_event(
        self, s: ShopScope, payment_id: str, kind: str, ref: str, amount_kop: int
    ) -> None:
        await payments.provider_event(self.shop(s), payment_id, kind, ref, amount_kop)

    async def review_payment(self, s: ShopScope, payment_id: str) -> None:
        await payments.review_payment(self.shop(s), payment_id)

    async def set_payer(self, s: ShopScope, payment_id: str, tg_user_id: int) -> None:
        await payments.set_payer(self.shop(s), payment_id, tg_user_id)

    async def cancel_payment(self, s: ShopScope, payment_id: str) -> None:
        await payments.cancel_payment(self.shop(s), payment_id)

    async def add_device(self, s: ShopScope, subscription_id: str, hwid: str) -> None:
        await panel.add_device(self.shop(s), subscription_id, hwid)

    async def sync_requests(self, s: ShopScope) -> list[str]:
        return await panel.sync_requests(self.shop(s))

    async def panel_fault(self, s: ShopScope, fault: str | None) -> None:
        await panel.panel_fault(self.shop(s), fault)

    async def sent(self, s: ShopScope) -> list[Sent]:
        return await outbox.sent(self.shop(s))

    async def jobs(self, s: ShopScope) -> list[JobRequest]:
        return await jobs.jobs(self.shop(s))

    async def add_operation(self, s: ShopScope, record: OperationRecord) -> None:
        await jobs.add_operation(self.shop(s), record)

    async def topup_shortfall(self, s: ShopScope, payment_id: str) -> int:
        return await balance.topup_shortfall(self.shop(s), payment_id)

    async def refund_to_balance(
        self, s: ShopScope, payment_id: str, amount_kop: int, refund_id: str
    ) -> None:
        await balance.refund_to_balance(self.shop(s), payment_id, amount_kop, refund_id)

    async def adjust_balance(
        self, s: ShopScope, customer_id: str, delta_kop: int, comment: str, ref: str
    ) -> None:
        await balance.adjust_balance(self.shop(s), customer_id, delta_kop, comment, ref)

    async def credit_referral(self, s: ShopScope, customer_id: str, amount_kop: int) -> None:
        await referrals.credit_referral(self.shop(s), customer_id, amount_kop)

    async def decide_withdrawal(
        self, s: ShopScope, withdrawal_id: str, action: str, reason: str | None = None
    ) -> None:
        await referrals.decide_withdrawal(self.shop(s), withdrawal_id, action, reason)

    async def annul_referral(
        self, s: ShopScope, payment_id: str, customer_id: str, level: int, comment: str
    ) -> None:
        await referrals.annul_referral(self.shop(s), payment_id, customer_id, level, comment)

    async def close_ticket(self, s: ShopScope, ticket_id: str) -> None:
        await support.close_ticket(self.shop(s), ticket_id)

    async def answer_ticket(self, s: ShopScope, ticket_id: str, body: str) -> None:
        await support.answer_ticket(self.shop(s), ticket_id, body)


def _wrap(port: Any, shop: Shop, name: str) -> Any:
    """The port as contracts see it: `fail_next` applies; the clock and None pass as they are."""
    if port is None or name == "clock":
        return port
    return _FailingPort(port, shop)


class _FailingPort:
    """Proxy whose methods raise `TemporaryFailure` once when named in `shop.failures`."""

    def __init__(self, port: Any, shop: Shop):
        self._port = port
        self._shop = shop

    def __repr__(self) -> str:
        return f"<fail_next {self._port!r}>"

    def __getattr__(self, name: str) -> Any:
        target = getattr(self._port, name)
        if name.startswith("_") or not callable(target):
            return target
        failures = self._shop.failures

        def check() -> None:
            if name in failures:
                failures.discard(name)
                raise TemporaryFailure(f"harness: fail_next({name})")

        if inspect.iscoroutinefunction(target):

            @functools.wraps(target)
            async def call(*args: Any, **kwargs: Any) -> Any:
                check()
                return await target(*args, **kwargs)

        else:

            @functools.wraps(target)
            def call(*args: Any, **kwargs: Any) -> Any:
                check()
                return target(*args, **kwargs)

        # `wraps` may copy a `__signature__` with `self`; `Backends` checks the bound one.
        call.__signature__ = inspect.signature(target)  # type: ignore[attr-defined]
        return call
