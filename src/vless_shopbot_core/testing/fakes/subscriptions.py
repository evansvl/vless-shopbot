"""Fake subscriptions, promo codes and panel."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from ...consent import needs_consent
from ...errors import (
    Conflict,
    Forbidden,
    InvalidInput,
    LimitReached,
    NotFound,
    SalesClosed,
    TemporaryFailure,
    TermsRequired,
)
from ...models import (
    ClaimResult,
    ConnectionInfo,
    Customer,
    Device,
    DeviceRemoval,
    ProfileStats,
    Promo,
    Quote,
    ShopScope,
    Subscription,
    SubscriptionExtras,
    TariffGroup,
)
from ...money.referrals import is_first_purchase
from ..data import SUBSCRIPTION_URL
from .ledgers import Ledgers
from .state import ShopState

CLAIM_ATTEMPTS = 5
UNLINK_BLOCKED = "Отвязка устройств ограничена владельцем. Обратитесь в поддержку."
PANEL_REVIEW = "Данные панели требуют проверки. Отвязка не отправлена."
CLAIM_WINDOW = timedelta(days=1)


class SubscriptionPorts(Ledgers):
    # Shared rules of the fakes

    def _check_can_buy(self, shop: ShopState, customer: Customer, new: bool) -> None:
        """Ban, documents, consent and open sales before a trial or an order (spec 4.4, 8.6)."""
        if customer.banned:
            raise Forbidden()
        sales = self._sales(shop)  # type: ignore[attr-defined]
        if shop.legal is None or not (sales.can_sell_new if new else sales.can_renew):
            raise SalesClosed(sales.reasons)
        if needs_consent(customer, shop.legal):
            raise TermsRequired()

    def _new_subscription(
        self,
        shop: ShopState,
        customer_id: str,
        tariff: TariffGroup,
        days: int,
        extra_devices: int = 0,
        is_trial: bool = False,
    ) -> Subscription:
        seq = 1 + sum(owner == customer_id for owner, _ in shop.subscriptions.values())
        subscription = Subscription(
            id=self._id("sub"),
            seq=seq,
            status="active",
            is_trial=is_trial,
            started_at=self._now,
            expires_at=self._now + timedelta(days=days),
            tariff_id=tariff.id,
            tariff_title=tariff.title,
            device_limit=tariff.devices.included + extra_devices,
            extra_devices=extra_devices,
        )
        shop.subscriptions[subscription.id] = (customer_id, subscription)
        shop.links[subscription.id] = f"{SUBSCRIPTION_URL}/{subscription.id}-1"
        self._request_sync(shop, subscription.id)
        return subscription

    def _change(self, shop: ShopState, subscription_id: str, days: int = 0, **changes):
        owner, subscription = shop.subscriptions[subscription_id]
        if days:
            start = max(self._now, subscription.expires_at)
            changes["expires_at"] = start + timedelta(days=days)
            changes["is_trial"] = False
        subscription = replace(subscription, **changes)
        shop.subscriptions[subscription_id] = (owner, subscription)
        self._request_sync(shop, subscription_id)
        return self._view(subscription)

    def _apply_quote(self, shop: ShopState, customer_id: str, quote: Quote) -> Subscription:
        """Applies a paid or redeemed order by its kind (spec 4.4)."""
        tariff = self._tariff(shop, quote.tariff_id)
        sub_id = quote.request.subscription_id
        if quote.kind == "purchase":
            return self._new_subscription(
                shop, customer_id, tariff, quote.grants_days, quote.extra_devices
            )
        assert sub_id is not None
        _, current = shop.subscriptions[sub_id]
        if quote.kind == "renewal":
            return self._change(
                shop,
                sub_id,
                quote.grants_days,
                tariff_id=tariff.id,
                tariff_title=tariff.title,
                extra_devices=quote.extra_devices,
                device_limit=quote.device_limit,
            )
        if quote.kind in ("upgrade", "downgrade"):
            return self._change(
                shop,
                sub_id,
                tariff_id=tariff.id,
                tariff_title=tariff.title,
                extra_devices=quote.extra_devices,
                device_limit=quote.device_limit,
            )
        return self._change(
            shop,
            sub_id,
            extra_devices=current.extra_devices + quote.extra_devices,
            device_limit=current.device_limit + quote.extra_devices,
        )

    # Subscriptions

    async def list(self, s: ShopScope, customer_id: str) -> list[Subscription]:
        """Subscriptions of the customer by number (spec 8.3)."""
        shop = self._shop(s, "list")
        self._customer(shop, customer_id)
        rows = [sub for owner, sub in shop.subscriptions.values() if owner == customer_id]
        return [self._view(sub) for sub in sorted(rows, key=lambda sub: sub.seq)]

    async def get(
        self, s: ShopScope, customer_id: str, subscription_id: str
    ) -> Subscription | None:
        """A foreign or missing subscription is None (spec 8.2)."""
        shop = self._shop(s, "get")
        try:
            return self._subscription(shop, customer_id, subscription_id)
        except NotFound:
            return None

    async def connection(
        self, s: ShopScope, customer_id: str, subscription_id: str
    ) -> ConnectionInfo:
        """The fake panel answers at once, so the link is always there (spec 4.12)."""
        shop = self._shop(s, "connection")
        sub = self._subscription(shop, customer_id, subscription_id)
        # A held subscription or a running «Сбросить ссылку» hands out no link (row 3.8).
        hidden = sub.retention != "none" or sub.rotation != "none"
        url = None if hidden else shop.links[subscription_id]
        return ConnectionInfo(subscription_id=subscription_id, url=url)

    async def start_trial(self, s: ShopScope, customer_id: str, request_key: str) -> Subscription:
        """One trial per customer of the shop (spec 4.4)."""
        shop = self._shop(s, "start_trial")

        def make() -> Subscription:
            customer = self._customer(shop, customer_id)
            days = shop.settings.trial.days
            if days <= 0:
                raise Conflict("Пробный период выключен.", "trial_disabled")
            self._check_can_buy(shop, customer, new=True)
            has_subscriptions = any(o == customer_id for o, _ in shop.subscriptions.values())
            if customer.trial_used_at is not None or has_subscriptions:
                raise Conflict("Пробный период уже использован.", "trial_used")
            shop.customers[customer_id] = replace(customer, trial_used_at=self._now)
            tariff = self._trial_tariff(shop)  # type: ignore[attr-defined]
            return self._new_subscription(shop, customer_id, tariff, days, is_trial=True)

        return self._view(self._once(shop, "start_trial", request_key, make))

    async def request_new_link(
        self, s: ShopScope, customer_id: str, subscription_id: str, request_key: str
    ) -> None:
        """Revokes the link: the fake panel issues the next one at once (spec 4.4)."""
        shop = self._shop(s, "request_new_link")
        sub = self._subscription(shop, customer_id, subscription_id)
        self._check_not_held(sub)
        if sub.rotation != "none":
            return  # the running one gives the new link (row 3.8)

        def make() -> None:
            link = shop.links[subscription_id]
            # Links of this fake end in -<n>; a link a test stored itself gets -2 first.
            suffix = link.rsplit("-", 1)[-1]
            number = int(suffix) + 1 if suffix.isdigit() else 2
            shop.links[subscription_id] = f"{SUBSCRIPTION_URL}/{subscription_id}-{number}"
            self._request_sync(shop, subscription_id)

        self._once(shop, "request_new_link", request_key, make)

    async def claim(
        self, s: ShopScope, customer_id: str, old_link: str, request_key: str
    ) -> ClaimResult:
        """The fake has no imported subscriptions: every attempt is not_found (spec 4.10)."""
        shop = self._shop(s, "claim")
        self._customer(shop, customer_id)

        def make() -> ClaimResult:
            recent = [
                at for at in shop.claims.get(customer_id, []) if at > self._now - CLAIM_WINDOW
            ]
            if len(recent) >= CLAIM_ATTEMPTS:
                raise LimitReached(retry_at=min(recent) + CLAIM_WINDOW)
            recent.append(self._now)
            shop.claims[customer_id] = recent
            return ClaimResult(status="not_found", attempts_left=CLAIM_ATTEMPTS - len(recent))

        return self._once(shop, "claim", request_key, make)

    async def profile(self, s: ShopScope, customer_id: str) -> ProfileStats:
        """Subscriptions and money spent by this customer (spec 3.3)."""
        shop = self._shop(s, "profile")
        customer = self._customer(shop, customer_id)
        paid = [
            row.payment
            for row in shop.payments.values()
            if row.customer_id == customer_id
            and row.payment.kind != "topup"
            and row.payment.status == "succeeded"
        ]
        return ProfileStats(
            subscriptions=sum(o == customer_id for o, _ in shop.subscriptions.values()),
            spent_kop=sum(p.amount_kop or 0 for p in paid if p.method in ("merchant", "balance")),
            spent_stars=sum(p.amount_stars or 0 for p in paid if p.method == "stars"),
            since=customer.started_at,
        )

    # Promos

    def _promo(self, shop: ShopState, customer_id: str, code: str) -> Promo:
        promo = shop.promos.get(code.strip().upper())
        if promo is None or (promo.ends_at is not None and promo.ends_at <= self._now):
            raise InvalidInput("Промокод не найден или больше не действует.")
        if (customer_id, promo.code) in shop.promo_used:
            raise InvalidInput("Этот промокод уже применён.")
        if promo.audience == "first_purchase" and not is_first_purchase(
            self._paid_kinds(shop, customer_id)
        ):
            raise InvalidInput("Этот промокод только для первой покупки.")
        if promo.audience == "renewal" and not any(
            owner == customer_id for owner, _ in shop.subscriptions.values()
        ):
            raise InvalidInput("Этот промокод только для продления.")
        return promo

    async def active(self, s: ShopScope, customer_id: str) -> Promo | None:
        """The remembered percent or fixed code (spec 4.5)."""
        shop = self._shop(s, "active")
        self._customer(shop, customer_id)
        code = shop.pending_promo.get(customer_id)
        return shop.promos.get(code) if code else None

    async def activate(self, s: ShopScope, customer_id: str, code: str) -> Promo:
        """Checks the code; a percent or fixed one is remembered for the next payment (spec 4.5)."""
        shop = self._shop(s, "activate")
        self._customer(shop, customer_id)
        promo = self._promo(shop, customer_id, code)
        if promo.reward_type != "free_days":
            shop.pending_promo[customer_id] = promo.code
        return promo

    async def apply_days(
        self,
        s: ShopScope,
        customer_id: str,
        code: str,
        subscription_id: str | None,
        request_key: str,
    ) -> Subscription:
        """Extends the subscription by the code's days or creates one (spec 4.4)."""
        shop = self._shop(s, "apply_days")

        def make() -> Subscription:
            customer = self._customer(shop, customer_id)
            promo = self._promo(shop, customer_id, code)
            if promo.reward_type != "free_days" or not promo.reward_days:
                raise InvalidInput("Этот промокод не даёт дней.")
            if subscription_id is not None:
                self._subscription(shop, customer_id, subscription_id)
                result = self._change(shop, subscription_id, promo.reward_days)
            else:
                self._check_can_buy(shop, customer, new=True)
                tariff = self._tariff(shop, promo.tariff_id)
                result = self._new_subscription(shop, customer_id, tariff, promo.reward_days)
            shop.promo_used.add((customer_id, promo.code))
            return result

        return self._view(self._once(shop, "apply_days", request_key, make))

    # SubscriptionExtrasSource

    async def subscription_extras(
        self, s: ShopScope, customer_id: str, subscription_id: str
    ) -> SubscriptionExtras:
        """The fake panel reports only what a test put in `panel_reports` (row 3.3)."""
        shop = self._shop(s, "subscription_extras")
        self._subscription(shop, customer_id, subscription_id)
        return shop.panel_reports.get(subscription_id, SubscriptionExtras())

    # PanelBackend

    def _own(self, shop: ShopState, subscription_id: str) -> Subscription:
        row = shop.subscriptions.get(subscription_id)
        if row is None:
            raise NotFound()
        return row[1]

    async def request_sync(self, s: ShopScope, subscription_id: str) -> None:
        """One pending sync per subscription (spec 5.6)."""
        shop = self._shop(s, "request_sync")
        self._own(shop, subscription_id)
        self._request_sync(shop, subscription_id)

    async def devices(self, s: ShopScope, subscription: Subscription) -> list[Device]:
        """Devices only for a subscription with a limit (spec 5.6)."""
        shop = self._shop(s, "devices")
        own = self._own(shop, subscription.id)
        if own.device_limit == 0 or own.retention != "none":
            return []  # a held subscription lists nothing (row 3.8)
        return list(shop.devices.get(subscription.id, []))

    async def remove_devices(
        self,
        s: ShopScope,
        subscription: Subscription,
        hwids: list[str],
        bulk: bool,
        request_key: str,
    ) -> DeviceRemoval:
        """The fake panel removes at once, as hosted does; a missing device changes nothing."""
        shop = self._shop(s, "remove_devices")
        owner, _ = shop.subscriptions.get(subscription.id) or (None, None)
        if owner is None:
            raise NotFound()
        self._check_not_held(self._own(shop, subscription.id))
        if owner in shop.unlink_blocked:
            raise Forbidden(UNLINK_BLOCKED, "device_unlink_blocked")
        # Hosted checks the panel before it sends: nothing is sent either way (row 3.8).
        if shop.panel_fault == "down":
            raise TemporaryFailure("panel unavailable")
        if shop.panel_fault == "review":
            raise Conflict(PANEL_REVIEW, "panel_review_required")
        devices = shop.devices.get(subscription.id, [])
        shop.devices[subscription.id] = [d for d in devices if d.hwid not in hwids]
        return "done"
