"""What a contract needs from an implementation besides its ports (plan 7.2).

The bot repository provides a harness for `memory` (`testing.fakes.MemoryHarness`) and for
standalone; vpn.supply provides one for its hosted adapters. A harness seeds shops, observes
what the ports queued and breaks the next call on purpose. Contracts call ports only through
`backends(scope)` and use the harness for nothing else.

The standard shop that `new_shop` creates, «Example VPN»:

- terms and policy are published, sales are open by merchant link and by stars, the bot is active;
- the trial is switched on for at least one day;
- at least two tariffs with different `tier_level`, each with a period priced in kopecks and in
  stars; the tariff of the lowest level has a device limit and sells extra devices;
- every period costs more than 100 ₽; the lowest tariff's first period costs less than 1 000 ₽;
- some new order (a period with the most extra devices its tariff sells) costs more than
  1 000 ₽, so at the lowest stars rate it needs more stars than one Telegram invoice takes;
- at least one merchant method; the main balance is off (spec 4.13: with it on, orders are paid
  only from the balance); switched on, it takes merchant topups from 100 ₽;
- referrals are on with withdrawal by `card` and `sbp`, the minimum for `card` above 50 ₽ and
  at most 100 ₽; three referral levels; an invited customer's first purchase gets a welcome
  discount above 0 %, shown as a `welcome` quote line; bonuses may pay up to 100 % of an order.

Contracts change settings only through `store_raw_setting` with valid values.

A customer is created through `Customers.touch`; the harness does not seed customers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from ...models import JobRequest, Promo, ShopScope
from ...operations import OperationRecord, OperationsQueue
from ...ports import Backends, BotDirectory, SettingsEditor


@dataclass(frozen=True)
class Sent:
    """A message an `Outbox` accepted: to a customer id or to "owner" (text or event kind)."""

    to: str
    request_key: str
    text: str


class Harness(Protocol):
    async def new_shop(self) -> ShopScope:
        """A new standard shop with its own bot, isolated from every other shop."""
        ...

    def backends(self, s: ShopScope) -> Backends:
        """The ports of the shop as the core gets them."""
        ...

    def settings_editor(self, s: ShopScope) -> SettingsEditor | None:
        """The editor of the shop's settings; None where the cabinet saves them (hosted)."""
        ...

    def directory(self) -> BotDirectory | None:
        """The bot directory; None where there is one bot per process (standalone)."""
        ...

    def operations(self, s: ShopScope) -> OperationsQueue | None:
        """The operations queue of the shop; None if the harness cannot seed records.

        The manual-review contracts need it: a dispute after a won one must appear there.
        """
        ...

    async def advance(self, delta: timedelta) -> None:
        """Moves the `Clock` of every shop forward."""
        ...

    async def close_sales(self, s: ShopScope) -> None:
        """Makes the storefront stop selling, for example by a team that is not active."""
        ...

    async def deactivate_bot(self, s: ShopScope) -> None:
        """Marks the shop's bot as not working."""
        ...

    async def fail_next(self, s: ShopScope, method: str) -> None:
        """The next call of the port method raises `TemporaryFailure` before writing anything."""
        ...

    async def review_payment(self, s: ShopScope, payment_id: str) -> None:
        """The backend sends the paid order of this payment to the owner's review, as it
        records it itself (row 3.8)."""
        ...

    async def panel_fault(self, s: ShopScope, fault: str | None) -> None:
        """The panel cannot be reached (`down`) or answers what cannot be verified (`review`)
        until `None` restores it (row 3.8)."""
        ...

    async def provider_paid(self, s: ShopScope, payment_id: str) -> None:
        """The merchant provider now reports this payment as paid."""
        ...

    async def add_device(self, s: ShopScope, subscription_id: str, hwid: str) -> None:
        """The panel now lists a device of the subscription."""
        ...

    def hold_states(self) -> tuple[str, ...]:
        """The `Subscription.retention` states `hold_subscription` can produce (row 3.8).

        `archived` is required of every implementation; `pending`, `in_flight` and `review` only
        where the backend has them. A contract runs once per declared state.
        """
        ...

    async def hold_subscription(self, s: ShopScope, subscription_id: str, state: str) -> None:
        """The backend holds the subscription for deletion from the panel, or has deleted it.

        `state` is one of `hold_states()`; the record is written as the backend itself writes
        it, so the ports must read it back as a held subscription.
        """
        ...

    async def open_rotation(self, s: ShopScope, subscription_id: str, review: bool) -> None:
        """A «Сбросить ссылку» of the subscription is still running, or stopped for the owner
        (`review`), as the backend itself records it."""
        ...

    async def lift_device_limit(self, s: ShopScope, subscription_id: str) -> None:
        """The subscription has no device limit, as an import or an old record without one
        (spec 3.3: 0 is «без лимита»)."""
        ...

    async def add_promo(self, s: ShopScope, promo: Promo) -> None:
        """A promo code of the shop, without usage limits."""
        ...

    async def credit_referral(self, s: ShopScope, customer_id: str, amount_kop: int) -> None:
        """A referral reward on the customer's referral balance."""
        ...

    async def provider_event(
        self, s: ShopScope, payment_id: str, kind: str, ref: str, amount_kop: int
    ) -> None:
        """The payment provider reports a merchant payment's refund, dispute or won dispute.

        `kind` is refund, dispute or dispute_won; `ref` is the provider's refund or dispute id
        (for dispute_won, the id of the dispute that was won). The implementation handles it as
        its webhook or payment worker does: one operation, a repeat writes nothing, and a
        dispute after a won one goes to the operations queue as `manual_review`.
        """
        ...

    async def topup_shortfall(self, s: ShopScope, payment_id: str) -> int:
        """`balance_shortfall_kop` of a topup: reversed money the balance no longer had (4.13)."""
        ...

    async def refund_to_balance(
        self, s: ShopScope, payment_id: str, amount_kop: int, refund_id: str
    ) -> None:
        """The owner refunds part of a balance payment back to the balance (spec 4.13)."""
        ...

    async def adjust_balance(
        self, s: ShopScope, customer_id: str, delta_kop: int, comment: str, ref: str
    ) -> None:
        """The owner changes a customer's balance by hand, with a comment (spec 4.13)."""
        ...

    async def reassign_subscription(
        self, s: ShopScope, subscription_id: str, customer_id: str
    ) -> None:
        """The owner moves a subscription to another customer of the bot (spec 4.4).

        Its payments move with it; their payer and whose balance was charged stay.
        """
        ...

    async def set_payer(self, s: ShopScope, payment_id: str, tg_user_id: int) -> None:
        """Another Telegram account is the payer of this payment (spec 3.3 payer_tg_user_id).

        For the withdrawal flags: in hosted the payer stays when a subscription moves to
        another user (spec 4.4); an implementation may set it directly in its tables.
        """
        ...

    async def cancel_payment(self, s: ShopScope, payment_id: str) -> None:
        """The system cancels a pending payment: its link expired or the provider said so."""
        ...

    async def decide_withdrawal(
        self, s: ShopScope, withdrawal_id: str, action: str, reason: str | None = None
    ) -> None:
        """The owner marks a withdrawal request paid or rejects it (`paid` or `reject`)."""
        ...

    async def annul_referral(
        self, s: ShopScope, payment_id: str, customer_id: str, level: int, comment: str
    ) -> None:
        """The owner annuls the referral accrual of one payment and level (spec 4.14)."""
        ...

    async def add_operation(self, s: ShopScope, record: OperationRecord) -> None:
        """A record in the operations queue of the shop."""
        ...

    async def store_raw_setting(self, s: ShopScope, path: str, value: object) -> None:
        """Writes a stored setting without the form's check, as an old installation could have.

        `path` is a dotted leaf path of `ShopSettings`. A valid value takes effect; an invalid one
        stays in storage and `SettingsSource.load` must warn about it.
        """
        ...

    async def close_ticket(self, s: ShopScope, ticket_id: str) -> None:
        """The team closes the ticket (cabinet or web panel; the bot core never closes one)."""
        ...

    async def answer_ticket(self, s: ShopScope, ticket_id: str, body: str) -> None:
        """The team answers the ticket (cabinet or web panel): open → answered (spec 8.7)."""
        ...

    async def sent(self, s: ShopScope) -> list[Sent]:
        """Messages the `Outbox` accepted, in order."""
        ...

    async def jobs(self, s: ShopScope) -> list[JobRequest]:
        """Jobs that `Jobs.schedule` queued and that have not run."""
        ...

    async def sync_requests(self, s: ShopScope) -> list[str]:
        """Subscription ids with a pending panel sync, one entry per queued sync."""
        ...
