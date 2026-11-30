"""In-memory implementations of every port (plan 7.1, `memory`).

`MemoryPlatform` is one object with the methods of all ports of `Backends` plus `BotDirectory`
and `Clock`: port method names never repeat, so it fits every field. It keeps many shops and
bots, and every call reads and writes only the shop of its `ShopScope`. Each call runs without
awaiting anything, so it is atomic under asyncio like one database transaction.

The fakes are deliberately simple: prices are not the real formula of `pricing`, the panel
answers at once, money rules of spec 4.13 and 4.14 come with row 1.7. They satisfy the contracts
in `testing.contracts`, and `MemoryHarness` is the harness those contracts run on.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

from ...models import CAPABILITIES, Device, JobRequest, Promo, ShopScope
from ...operations import OperationRecord
from ...ports import Backends
from .. import data
from ..contracts.harness import Sent
from .admin import MemoryOperationsQueue, MemorySettingsEditor
from .delivery import DeliveryPorts
from .payments import PaymentPorts
from .referrals import ReferralPorts, payout_hint
from .shop import ShopPorts
from .state import ShopState

__all__ = [
    "MemoryHarness",
    "MemoryOperationsQueue",
    "MemoryPlatform",
    "MemorySettingsEditor",
    "payout_hint",
]


class MemoryPlatform(ShopPorts, PaymentPorts, ReferralPorts, DeliveryPorts):
    """All ports of many shops in memory."""

    def __init__(
        self,
        now: datetime = data.T0,
        capabilities: frozenset[str] | set[str] = frozenset(CAPABILITIES),
    ):
        super().__init__(now, frozenset(capabilities))

    def add_shop(self) -> ShopScope:
        """A new standard shop (`contracts.Harness`) with its own bot; the scope is hosted-like."""
        number = len(self._shops) + 1
        bot_id = f"bot-{number}"
        scope = ShopScope(
            shop_id=bot_id,
            bot_id=bot_id,
            bot_code=f"exm{number:03d}",
            tg_bot_id=7_000_000_000 + number,
        )
        self._shops[scope.shop_id] = ShopState(
            scope=scope,
            stored=data.settings().model_dump(),
            legal=data.legal_set(),
            tariffs=data.TARIFFS,
        )
        return scope

    def state(self, s: ShopScope) -> ShopState:
        return self._shop(s)

    def backends(self, s: ShopScope) -> Backends:
        self._shop(s)
        has = self._capabilities
        ports = {name: self for name in _REQUIRED}
        return Backends(
            **ports,
            promos=self if "promos" in has else None,
            referrals=self if "referrals" in has else None,
        )


_REQUIRED = (
    "settings",
    "legal",
    "storefront",
    "customers",
    "catalog",
    "subscriptions",
    "payments",
    "merchant",
    "panel",
    "outbox",
    "jobs",
    "clock",
    "support_desk",
    "balance",
)


class MemoryHarness:
    """`contracts.Harness` for `MemoryPlatform`."""

    def __init__(self, platform: MemoryPlatform | None = None):
        self.platform = platform or MemoryPlatform()

    async def new_shop(self) -> ShopScope:
        return self.platform.add_shop()

    def backends(self, s: ShopScope) -> Backends:
        return self.platform.backends(s)

    def settings_editor(self, s: ShopScope) -> MemorySettingsEditor:
        return MemorySettingsEditor(self.platform, self.platform.state(s))

    def directory(self) -> MemoryPlatform:
        return self.platform

    def operations(self, s: ShopScope) -> MemoryOperationsQueue:
        return MemoryOperationsQueue(self.platform, self.platform.state(s))

    async def advance(self, delta: timedelta) -> None:
        self.platform.advance(delta)

    async def close_sales(self, s: ShopScope) -> None:
        self.platform.state(s).sales_open = False

    async def deactivate_bot(self, s: ShopScope) -> None:
        self.platform.state(s).bot_active = False

    async def fail_next(self, s: ShopScope, method: str) -> None:
        self.platform.state(s).failures.add(method)

    async def provider_paid(self, s: ShopScope, payment_id: str) -> None:
        self.platform.state(s).provider_paid.add(payment_id)

    async def add_device(self, s: ShopScope, subscription_id: str, hwid: str) -> None:
        device = Device(hwid=hwid, platform="Android", created_at=self.platform.now())
        self.platform.state(s).devices.setdefault(subscription_id, []).append(device)

    async def add_promo(self, s: ShopScope, promo: Promo) -> None:
        code = promo.code.strip().upper()
        self.platform.state(s).promos[code] = replace(promo, code=code)

    async def credit_referral(self, s: ShopScope, customer_id: str, amount_kop: int) -> None:
        shop = self.platform.state(s)
        shop.referral_ledger.setdefault(customer_id, []).append(("reward", amount_kop))

    async def add_operation(self, s: ShopScope, record: OperationRecord) -> None:
        self.platform.state(s).operations[(record.kind, record.id)] = record

    async def store_raw_setting(self, s: ShopScope, path: str, value: object) -> None:
        self.platform.store_raw(s, path, value)

    async def close_ticket(self, s: ShopScope, ticket_id: str) -> None:
        row = self.platform.state(s).tickets[ticket_id]
        row.ticket = replace(row.ticket, status="closed", just_opened=False)

    async def sent(self, s: ShopScope) -> list[Sent]:
        return list(self.platform.state(s).sent)

    async def jobs(self, s: ShopScope) -> list[JobRequest]:
        return list(self.platform.state(s).jobs)

    async def sync_requests(self, s: ShopScope) -> list[str]:
        return list(self.platform.state(s).syncs)
