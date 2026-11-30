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
- at least one merchant method; the main balance is off (spec 4.13: with it on, orders are paid
  only from the balance); switched on, it takes merchant topups from 100 ₽;
- referrals are on with withdrawal by `card` and `sbp`, the minimum for `card` above 50 ₽ and at most 100 ₽.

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
        """The operations queue of the shop; None if the harness cannot seed records."""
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

    async def provider_paid(self, s: ShopScope, payment_id: str) -> None:
        """The merchant provider now reports this payment as paid."""
        ...

    async def add_device(self, s: ShopScope, subscription_id: str, hwid: str) -> None:
        """The panel now lists a device of the subscription."""
        ...

    async def add_promo(self, s: ShopScope, promo: Promo) -> None:
        """A promo code of the shop, without usage limits."""
        ...

    async def credit_referral(self, s: ShopScope, customer_id: str, amount_kop: int) -> None:
        """A referral reward on the customer's referral balance."""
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

    async def sent(self, s: ShopScope) -> list[Sent]:
        """Messages the `Outbox` accepted, in order."""
        ...

    async def jobs(self, s: ShopScope) -> list[JobRequest]:
        """Jobs that `Jobs.schedule` queued and that have not run."""
        ...

    async def sync_requests(self, s: ShopScope) -> list[str]:
        """Subscription ids with a pending panel sync, one entry per queued sync."""
        ...
