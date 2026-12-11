"""State of one in-memory shop and the helpers every fake port shares."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from ...errors import Conflict, NotFound, TemporaryFailure
from ...models import (
    Customer,
    Device,
    InvoiceState,
    JobRequest,
    LegalSet,
    LoadedSettings,
    Payment,
    Promo,
    Quote,
    Settlement,
    ShopScope,
    Subscription,
    SubscriptionExtras,
    TariffGroup,
    Ticket,
    WithdrawalRequest,
)
from ...money.balance import BalanceEntry, RefundEvent, ThenPaySnapshot
from ...money.bonuses import BonusEntry
from ...money.referrals import JournalEntry
from ...operations import OperationRecord, ResolutionEntry
from ...settings import ShopSettings
from ...settings.validation import load_stored
from ..contracts.harness import Sent

HELD = "Удаление VPN-подписки требует проверки. Изменения этой подписки временно недоступны."
"""The refusal of a change to a held subscription, as the engine words it (row 3.8)."""


@dataclass
class PaymentRow:
    payment: Payment
    customer_id: str
    settlement: Settlement | None = None
    tg_charge_id: str | None = None
    spend: BonusEntry | None = None  # bonuses reserved for this payment (spec 4.5)
    then_pay: ThenPaySnapshot | None = None  # «top up and pay» snapshot of a topup (spec 4.13)
    credit_kop: int = 0  # what a topup credits to the main balance
    accrual_kop: int = 0  # rubles a referral accrual counts from (spec 4.5: stars in rubles)
    balance_shortfall_kop: int = 0  # topup money already spent when it was reversed (4.13)
    refunded_kop: int = 0  # refunded to the balance by the owner, for a balance payment (4.13)
    paid_by_topup: str | None = None  # the «top up and pay» topup whose `then_pay` paid it
    paid_at: datetime | None = None  # when the payment succeeded
    invoice_claimed_at: datetime | None = None  # the stars invoice is being sent (spec 4.5)
    invoice_sent: bool = False  # it went out: never claimed again


@dataclass(frozen=True)
class Row[E]:
    """A journal row as stored: the entry, its id and when it was written."""

    entry: E
    id: str
    at: datetime


@dataclass
class TicketRow:
    customer_id: str
    ticket: Ticket
    messages: list[datetime] = field(default_factory=list)


@dataclass
class ShopState:
    scope: ShopScope
    # Settings as stored: a raw nested dict, checked only when read (`settings`).
    stored: dict[str, Any]
    legal: LegalSet | None
    tariffs: tuple[TariffGroup, ...]
    revision: int = 1
    sales_open: bool = True
    bot_active: bool = True
    customers: dict[str, Customer] = field(default_factory=dict)
    by_tg: dict[int, str] = field(default_factory=dict)
    # Subscription id -> (owner customer id, subscription).
    subscriptions: dict[str, tuple[str, Subscription]] = field(default_factory=dict)
    links: dict[str, str] = field(default_factory=dict)
    quotes: dict[str, tuple[str, Quote]] = field(default_factory=dict)
    payments: dict[str, PaymentRow] = field(default_factory=dict)
    invoices: dict[str, InvoiceState] = field(default_factory=dict)
    provider_paid: set[str] = field(default_factory=set)
    # Results of creating calls by (method, request_key): a repeat returns them.
    once: dict[tuple[str, str], Any] = field(default_factory=dict)
    devices: dict[str, list[Device]] = field(default_factory=dict)
    # Panel reports by subscription id (`SubscriptionExtrasSource`) and customers the owner
    # forbade to remove devices (`PanelBackend.remove_devices`), row 3.3.
    panel_reports: dict[str, SubscriptionExtras] = field(default_factory=dict)
    unlink_blocked: set[str] = field(default_factory=set)
    promos: dict[str, Promo] = field(default_factory=dict)
    promo_used: set[tuple[str, str]] = field(default_factory=set)
    pending_promo: dict[str, str] = field(default_factory=dict)
    # Journals of spec 3.3: balance_ledger, the spend rows of bonus_ledger, and the referral rows
    # of bonus_ledger and referral_ledger (`money.referrals.JournalEntry`).
    balance_rows: list[Row[BalanceEntry]] = field(default_factory=list)
    bonus_rows: list[Row[BonusEntry]] = field(default_factory=list)
    journal_rows: list[Row[JournalEntry]] = field(default_factory=list)
    # payment_refund_events: (payment id, ref) -> event (spec 3.3, 4.13, 4.14).
    refund_events: dict[tuple[str, str], RefundEvent] = field(default_factory=dict)
    # Payout details by (customer id, method): (details, hint, updated_at).
    payout: dict[tuple[str, str], tuple[str, str, datetime]] = field(default_factory=dict)
    withdrawals: dict[str, tuple[str, WithdrawalRequest]] = field(default_factory=dict)
    tickets: dict[str, TicketRow] = field(default_factory=dict)
    next_ticket_seq: int = 1
    claims: dict[str, list[datetime]] = field(default_factory=dict)
    sent: list[Sent] = field(default_factory=list)
    jobs: list[JobRequest] = field(default_factory=list)
    syncs: list[str] = field(default_factory=list)
    failures: set[str] = field(default_factory=set)
    panel_fault: str | None = None
    operations: dict[tuple[str, str], OperationRecord] = field(default_factory=dict)
    resolutions: list[ResolutionEntry] = field(default_factory=list)

    @property
    def loaded(self) -> LoadedSettings:
        """The stored dict checked now, as `SettingsSource.load` gives it (plan 7.2)."""
        return load_stored(self.stored)

    @property
    def settings(self) -> ShopSettings:
        return self.loaded.settings


def _set_path(tree: dict[str, Any], path: str, value: object) -> None:
    *parents, last = path.split(".")
    for part in parents:
        node = tree.get(part)
        if not isinstance(node, dict):
            node = tree[part] = {}
        tree = node
    tree[last] = value


def _get_path(tree: Any, path: str) -> Any:
    for part in path.split("."):
        tree = tree[part]
    return tree


def store_path(shop: ShopState, path: str, value: object) -> None:
    """Writes one stored value as it is; checking happens on every read."""
    _set_path(shop.stored, path, value)
    shop.revision += 1


def store_saved(shop: ShopState, saved: ShopSettings, paths) -> None:
    """Writes the saved values of the patched paths; other stored values stay untouched."""
    dumped = saved.model_dump()
    for path in paths:
        _set_path(shop.stored, path, _get_path(dumped, path))
    shop.revision += 1


class Base:
    """Shared state and helpers; the port mixins build on it."""

    def __init__(self, now: datetime, capabilities: frozenset[str]):
        self._now = now
        self._capabilities = capabilities
        self._shops: dict[str, ShopState] = {}
        self._counter = 0

    # Clock

    def now(self) -> datetime:
        """Current time in UTC; tests move it with `advance` (plan 3.2)."""
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now += delta

    # Helpers

    def _id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter}"

    def _shop(self, s: ShopScope, method: str | None = None) -> ShopState:
        """The shop of the scope; raises a planned `TemporaryFailure` before any write."""
        shop = self._shops.get(s.shop_id)
        if shop is None or shop.scope != s:
            raise NotFound("Магазин не найден.")
        if method is not None and method in shop.failures:
            shop.failures.discard(method)
            raise TemporaryFailure(f"planned failure of {method}")
        return shop

    def _customer(self, shop: ShopState, customer_id: str) -> Customer:
        customer = shop.customers.get(customer_id)
        if customer is None:
            raise NotFound()
        return customer

    @staticmethod
    def _once(shop: ShopState, method: str, request_key: str, make: Callable[[], Any]) -> Any:
        """Runs `make` once per (method, request_key); a repeat returns the first result.

        A refusal is not remembered: nothing was written, so a repeat checks again.
        """
        key = (method, request_key)
        if key not in shop.once:
            shop.once[key] = make()
        return shop.once[key]

    def _subscription(
        self, shop: ShopState, customer_id: str, subscription_id: str
    ) -> Subscription:
        row = shop.subscriptions.get(subscription_id)
        if row is None or row[0] != customer_id:
            raise NotFound()
        return self._view(row[1])

    @staticmethod
    def _check_not_held(subscription: Subscription) -> None:
        """A held subscription changes nothing until the owner decides (row 3.8)."""
        if subscription.retention != "none":
            raise Conflict(HELD, "subscription_held")

    def _view(self, subscription: Subscription) -> Subscription:
        status = "active" if subscription.expires_at > self._now else "expired"
        return replace(subscription, status=status)

    def _tariff(self, shop: ShopState, tariff_id: str | None) -> TariffGroup:
        for tariff in shop.tariffs:
            if tariff.id == tariff_id:
                return tariff
        raise NotFound("Тариф не найден.")

    def _request_sync(self, shop: ShopState, subscription_id: str) -> None:
        if subscription_id not in shop.syncs:
            shop.syncs.append(subscription_id)
