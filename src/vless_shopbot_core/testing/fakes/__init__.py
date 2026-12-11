"""In-memory implementations of every port (plan 7.1, `memory`).

`MemoryPlatform` is one object with the methods of all ports of `Backends` plus `BotDirectory`
and `Clock`: port method names never repeat, so it fits every field. It keeps many shops and
bots, and every call reads and writes only the shop of its `ShopScope`. Each call runs without
awaiting anything, so it is atomic under asyncio like one database transaction.

The fakes are deliberately simple: prices are not the real formula of `pricing` and the panel
answers at once. Money is not simplified: every decision of spec 4.13 and 4.14 comes from
`vless_shopbot_core.money`, the fakes only store its rows. They satisfy the contracts in
`testing.contracts`, and `MemoryHarness` is the harness those contracts run on. Provider events
and owner actions, which are not ports, are plain methods here (`provider_event`,
`cancel_payment`, `owner_decides_withdrawal`, `owner_annuls`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta

from ...errors import Conflict
from ...models import CAPABILITIES, Device, JobRequest, Promo, ShopScope, TariffGroup
from ...operations import OperationRecord
from ...ports import Backends
from .. import data
from ..contracts.harness import Sent
from .admin import MemoryOperationsQueue, MemorySettingsEditor
from .delivery import DeliveryPorts
from .payments import PaymentPorts
from .referrals import ReferralPorts, payout_hint
from .shop import ShopPorts
from .state import ShopState, store_path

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
        *,
        tariffs: tuple[TariffGroup, ...] = data.TARIFFS,
        settings: Mapping[str, object] | None = None,
    ):
        """`tariffs` and `settings` (dotted paths of stored values) vary the standard shop
        within what `contracts.Harness` allows, to show the contracts do not lean on one price."""
        super().__init__(now, frozenset(capabilities))
        self._tariffs = tariffs
        self._settings_patch = dict(settings or {})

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
        shop = ShopState(
            scope=scope,
            stored=data.settings().model_dump(),
            legal=data.legal_set(),
            tariffs=self._tariffs,
        )
        for path, value in self._settings_patch.items():
            store_path(shop, path, value)
        self._shops[scope.shop_id] = shop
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
            extras=self,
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

    async def review_payment(self, s: ShopScope, payment_id: str) -> None:
        row = self.platform.state(s).payments[payment_id]
        row.payment = replace(row.payment, review=True)

    async def panel_fault(self, s: ShopScope, fault: str | None) -> None:
        self.platform.state(s).panel_fault = fault

    async def provider_paid(self, s: ShopScope, payment_id: str) -> None:
        self.platform.state(s).provider_paid.add(payment_id)

    async def add_device(self, s: ShopScope, subscription_id: str, hwid: str) -> None:
        device = Device(hwid=hwid, platform="Android", created_at=self.platform.now())
        self.platform.state(s).devices.setdefault(subscription_id, []).append(device)

    async def add_promo(self, s: ShopScope, promo: Promo) -> None:
        code = promo.code.strip().upper()
        self.platform.state(s).promos[code] = replace(promo, code=code)

    async def credit_referral(self, s: ShopScope, customer_id: str, amount_kop: int) -> None:
        self.platform.credit_referral(s, customer_id, amount_kop)

    async def provider_event(
        self, s: ShopScope, payment_id: str, kind: str, ref: str, amount_kop: int
    ) -> None:
        self.platform.provider_event(s, payment_id, kind, ref, amount_kop)  # type: ignore[arg-type]

    async def topup_shortfall(self, s: ShopScope, payment_id: str) -> int:
        return self.platform.topup_shortfall(s, payment_id)

    async def refund_to_balance(
        self, s: ShopScope, payment_id: str, amount_kop: int, refund_id: str
    ) -> None:
        self.platform.refund_to_balance(s, payment_id, amount_kop, refund_id)

    async def adjust_balance(
        self, s: ShopScope, customer_id: str, delta_kop: int, comment: str, ref: str
    ) -> None:
        self.platform.adjust_balance(s, customer_id, delta_kop, comment, ref)

    async def reassign_subscription(
        self, s: ShopScope, subscription_id: str, customer_id: str
    ) -> None:
        self.platform.reassign_subscription(s, subscription_id, customer_id)

    def hold_states(self) -> tuple[str, ...]:
        return ("pending", "in_flight", "review", "archived")

    async def hold_subscription(self, s: ShopScope, subscription_id: str, state: str) -> None:
        shop = self.platform.state(s)
        owner, sub = shop.subscriptions[subscription_id]
        shop.subscriptions[subscription_id] = (owner, replace(sub, retention=state))

    async def open_rotation(self, s: ShopScope, subscription_id: str, review: bool) -> None:
        shop = self.platform.state(s)
        owner, sub = shop.subscriptions[subscription_id]
        rotation = "review" if review else "pending"
        shop.subscriptions[subscription_id] = (owner, replace(sub, rotation=rotation))

    async def lift_device_limit(self, s: ShopScope, subscription_id: str) -> None:
        shop = self.platform.state(s)
        owner, sub = shop.subscriptions[subscription_id]
        shop.subscriptions[subscription_id] = (
            owner,
            replace(sub, device_limit=0, extra_devices=0),
        )

    async def set_payer(self, s: ShopScope, payment_id: str, tg_user_id: int) -> None:
        self.platform.set_payer(s, payment_id, tg_user_id)

    async def cancel_payment(self, s: ShopScope, payment_id: str) -> None:
        self.platform.cancel_payment(s, payment_id)

    async def decide_withdrawal(
        self, s: ShopScope, withdrawal_id: str, action: str, reason: str | None = None
    ) -> None:
        self.platform.owner_decides_withdrawal(s, withdrawal_id, action, reason)  # type: ignore[arg-type]

    async def annul_referral(
        self, s: ShopScope, payment_id: str, customer_id: str, level: int, comment: str
    ) -> None:
        self.platform.owner_annuls(s, payment_id, customer_id, level, comment)

    async def add_operation(self, s: ShopScope, record: OperationRecord) -> None:
        self.platform.state(s).operations[(record.kind, record.id)] = record

    async def store_raw_setting(self, s: ShopScope, path: str, value: object) -> None:
        self.platform.store_raw(s, path, value)

    async def close_ticket(self, s: ShopScope, ticket_id: str) -> None:
        row = self.platform.state(s).tickets[ticket_id]
        row.ticket = replace(row.ticket, status="closed", just_opened=False)

    async def answer_ticket(self, s: ShopScope, ticket_id: str, body: str) -> None:
        row = self.platform.state(s).tickets[ticket_id]
        if row.ticket.status == "closed":
            raise Conflict("Обращение закрыто.")
        row.ticket = replace(row.ticket, status="answered", just_opened=False)

    async def sent(self, s: ShopScope) -> list[Sent]:
        return list(self.platform.state(s).sent)

    async def jobs(self, s: ShopScope) -> list[JobRequest]:
        return list(self.platform.state(s).jobs)

    async def sync_requests(self, s: ShopScope) -> list[str]:
        return list(self.platform.state(s).syncs)
