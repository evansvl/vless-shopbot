"""What the store ports of one installation share (plan 3.3, row 2.2).

The ports wrap the storage of `vless_shopbot_infrastructure`: accounts are `v5_accounts`, tariffs are
`v5_products` with the periods of `v5_settings["periods"]`, the one subscription of an account is
`v5_subscriptions` with its `v5_segments`, quotes are `v5_quotes`, documents and consents are
`v5_settings["legal"]` and `v6_legal_consents`, promo codes are `v5_settings["discounts"]`.
Engine helpers (`Commerce._account`, `Commerce._promo`, `assign_new_referrer`, `Legal`) do the
checks they already do; the business rules of the ports come from the core.

Values the engine schema has no column for live in `v5_settings` under keys of their own, as the
engine already keeps `trial:<id>` and similar markers there (gaps for stage 6):

- `idem:<method>:<digest>`: the result of a creating call by (method, `request_key`);
- `bot-user:<account id>`: first name, language and receipt email of a customer;
- `legal_editions`: numbered editions of the installation's own documents (plan 10.7, p. 5);
"""

from __future__ import annotations

import hashlib
import importlib
from collections.abc import Callable
from contextvars import ContextVar
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, OperationalError

from vless_shopbot_core.errors import DomainError, NotFound, TemporaryFailure
from vless_shopbot_infrastructure.db import Account, Block, Setting
from vless_shopbot_infrastructure.db import now as _system_now

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from vless_shopbot_core.models import ShopScope
    from vless_shopbot_infrastructure.commerce import Commerce

    from ..context import StandaloneContext

__all__ = ["COMMERCE_KEY", "Store", "StoreNotConfigured", "kop", "rubles"]

COMMERCE_KEY = "store.commerce"
"""`ctx.extra` key of the installation's runtime `Commerce`, put there by the runtime builder."""


ENGINE_MODULES = (
    "shop_bot.port.commerce",
    "shop_bot.port.payments",
    "vless_shopbot_infrastructure.accounts",
    "vless_shopbot_infrastructure.admin_operations",
    "vless_shopbot_infrastructure.billing",
    "vless_shopbot_infrastructure.commerce",
    "vless_shopbot_infrastructure.loyalty",
    "vless_shopbot_infrastructure.notifications",
    "vless_shopbot_infrastructure.panel_entitlements",
    "vless_shopbot_infrastructure.promos",
    "vless_shopbot_infrastructure.provisioning",
    "vless_shopbot_infrastructure.refund_reviews",
    "vless_shopbot_infrastructure.retention",
    "vless_shopbot_infrastructure.subscription_archive",
)
"""Engine modules on the store's and payments' paths whose `now()` follows the shop's clock."""

_ENGINE_CLOCK: ContextVar[Callable[[], datetime] | None] = ContextVar(
    "store_engine_clock", default=None
)


def _engine_now() -> datetime:
    clock = _ENGINE_CLOCK.get()
    return clock() if clock is not None else _system_now()


def _follow_the_shop_clock() -> None:
    """Points `now` of the engine modules at `_engine_now`.

    Outside a store call (`Store.call` sets the clock in its worker thread) it is the system
    time, as before; inside one it is `ctx.clock`, so the engine's grants, gifts and quotes are
    stamped on the same clock as the ports (in production both are the system clock).
    """
    for name in ENGINE_MODULES:
        module = importlib.import_module(name)
        if getattr(module, "now", None) is _system_now:
            module.now = _engine_now


def on_the_shop_clock(clock: Callable[[], datetime], fn: Callable[..., Any]) -> Callable[[], Any]:
    """`fn` for a worker thread with the engine's `now()` on `clock` (`_follow_the_shop_clock`).

    The store and the payment ports call the engine this way: the ports stamp quotes on the
    shop's clock, so the engine checks them on it too (in production both are the system clock).
    It covers the module-level `now()` of `ENGINE_MODULES` only. Column defaults of
    `vless_shopbot_infrastructure.db` (for example `Job.available_at`, `created_at`) and SQL `now()`
    stay on the system clock; code that compares times sets them from `ctx.clock` itself.
    """
    _follow_the_shop_clock()

    def run() -> Any:
        token = _ENGINE_CLOCK.set(clock)
        try:
            return fn()
        finally:
            _ENGINE_CLOCK.reset(token)

    return run


class StoreNotConfigured(RuntimeError):
    """The installation did not give the store ports its runtime `Commerce`."""


# Postgres errors that a repeat may not meet: serialization, deadlock, lock timeout.
_RETRYABLE_SQLSTATES = frozenset({"40001", "40P01", "55P03"})


def kop(rubles_value: Decimal | str | int) -> int:
    """Kopecks of an engine amount in rubles, rounded half up (spec 3.3)."""
    value = Decimal(str(rubles_value)) * 100
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def rubles(amount_kop: int) -> Decimal:
    """An engine amount in rubles for kopecks."""
    return (Decimal(amount_kop) / 100).quantize(Decimal("0.01"))


def digest(value: str, size: int = 40) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:size]


class Store:
    """The context, the engine `Commerce` and the checks every port makes."""

    def __init__(self, ctx: StandaloneContext):
        self.ctx = ctx
        engine = ctx.extra.get(COMMERCE_KEY)
        if engine is None:
            # A plain `Commerce(ctx.db)` has no runtime policy: its provisioning payloads carry
            # no scope, and production would never run them. Refuse instead of selling so.
            raise StoreNotConfigured(
                f'ctx.extra["{COMMERCE_KEY}"] is missing: the runtime builder must share the '
                "installation's Commerce (panel, runtime policy) with the standalone ports"
            )
        self.engine: Commerce = engine
        _follow_the_shop_clock()

    # Calls

    def check(self, s: ShopScope) -> None:
        """A scope of another shop sees nothing here: the installation has one shop."""
        scope = self.ctx.scope
        if s.shop_id != scope.shop_id or s.bot_id != scope.bot_id:
            raise NotFound("Магазин не найден.")

    def now(self) -> datetime:
        return self.ctx.clock.now()

    @property
    def environment(self) -> str:
        """`environment` of the rows the ports create, as the engine names it."""
        engine = self.engine
        if engine.scoped_payments:
            return "scoped_live"
        return "live" if engine.live else "local_test" if engine.local_test else "sandbox"

    async def run(self, fn: Callable[..., Any], /, *args: Any) -> Any:
        """Runs `fn(session, *args)` in one transaction in a worker thread (see `call`)."""

        def work() -> Any:
            with self.ctx.transaction() as session:
                return fn(session, *args)

        return await self.call(work)

    async def call(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
        """Runs blocking database work, such as an engine method, in a worker thread.

        A lost connection, a deadlock or a serialization failure is `TemporaryFailure`: the
        transaction is rolled back, so the repeat of the update finds nothing written.
        """
        work = on_the_shop_clock(self.ctx.clock.now, lambda: fn(*args, **kwargs))
        try:
            return await self.ctx.run(work)
        except DomainError:
            raise
        except OperationalError as error:
            raise TemporaryFailure("База данных временно недоступна.") from error
        except DBAPIError as error:
            if error.connection_invalidated or _sqlstate(error) in _RETRYABLE_SQLSTATES:
                raise TemporaryFailure("База данных временно недоступна.") from error
            raise

    async def settings(self):
        """`ShopSettings` of the shop through the `SettingsSource` port (row 2.1)."""
        return (await self.ctx.settings()).settings

    # Accounts

    def owner_account_id(self) -> int:
        """The owner's account, the actor of owner grants (`Web.actor` of the running bot)."""
        owner = getattr(self.engine.public_settings, "owner_id", None)
        if not owner:
            raise StoreNotConfigured(
                f'ctx.extra["{COMMERCE_KEY}"] has no owner (`public_settings.owner_id`): '
                "the trial is the owner's grant"
            )
        return int(self.engine.resolve_telegram(int(owner))["id"])

    def account_in(self, session: Session, customer_id: str, lock: bool = False) -> Account:
        """The account of a customer id; a malformed, merged-away or missing id is `NotFound`."""
        try:
            identifier = int(customer_id)
        except (TypeError, ValueError):
            raise NotFound() from None
        if not 0 < identifier < 2**63:
            raise NotFound()
        try:
            # The ban is the ports' own check (`banned_at_in`): a banned customer is still read.
            return self.engine._account(session, identifier, lock, customer=False)
        except DomainError as error:
            if error.code == "not_found":
                raise NotFound() from None
            raise

    def banned_at_in(self, session: Session, account: Account) -> datetime | None:
        """Start of the account's active block by the owner (`Block`, as the engine checks it)."""
        return session.scalar(
            select(Block.started_at)
            .where(
                Block.context == "account:" + str(account.id),
                Block.revoked_at.is_(None),
                Block.ends_at > self.now(),
            )
            .order_by(Block.started_at)
            .limit(1)
        )

    # Settings rows

    @staticmethod
    def setting_in(session: Session, key: str, fallback: Any = None) -> Any:
        row = session.get(Setting, key)
        return row.value if row is not None else fallback

    @staticmethod
    def put_setting_in(session: Session, key: str, value: Any) -> None:
        row = session.get(Setting, key)
        if row is None:
            session.add(Setting(key=key, value=value))
        elif row.value != value:
            row.value = value

    # Idempotency of creating calls (ports.py: unique per (method, request_key))

    @staticmethod
    def _once_key(method: str, request_key: str) -> str:
        return f"idem:{method}:{digest(request_key)}"

    def recorded_in(
        self, session: Session, method: str, request_key: str, customer_id: str
    ) -> dict | None:
        """What the first call with this key wrote; a key of another customer is `NotFound`."""
        value = self.setting_in(session, self._once_key(method, request_key))
        if value is None:
            return None
        if value.get("customer_id") != customer_id:
            raise NotFound()
        return value["result"]

    def forget_in(self, session: Session, method: str, request_key: str) -> None:
        """Drops the record of a call that ended in a refusal after it was written."""
        row = session.get(Setting, self._once_key(method, request_key))
        if row is not None:
            session.delete(row)

    def record_in(
        self, session: Session, method: str, request_key: str, customer_id: str, result: dict
    ) -> None:
        """Remembers the result of a call in its own transaction; a refusal is never recorded."""
        session.add(
            Setting(
                key=self._once_key(method, request_key),
                value={"customer_id": customer_id, "result": result, "at": self.now().isoformat()},
            )
        )


def _sqlstate(error: DBAPIError) -> str | None:
    original = error.orig
    return getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
