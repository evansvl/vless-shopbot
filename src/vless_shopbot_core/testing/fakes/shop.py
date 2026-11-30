"""Fake settings, documents, storefront, directory, customers and catalog."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from ...errors import InvalidInput, NotFound
from ...models import (
    BotHandle,
    Customer,
    LegalSet,
    LoadedSettings,
    Purpose,
    Quote,
    QuoteKind,
    QuoteLine,
    QuoteRequest,
    SalesStatus,
    ShopScope,
    TariffGroup,
    TariffOption,
    TgUser,
    TrialOffer,
)
from .state import Base, ShopState, store_path

QUOTE_TTL = timedelta(minutes=15)


class ShopPorts(Base):
    # BotDirectory

    async def resolve(self, bot_id: str) -> BotHandle | None:
        """Bot by id with its scope; None for an unknown bot (plan 3.2)."""
        for shop in self._shops.values():
            if shop.scope.bot_id == bot_id:
                token = f"{shop.scope.tg_bot_id}:example-token"
                return BotHandle(scope=shop.scope, token=token, active=shop.bot_active)
        return None

    # SettingsSource

    async def load(self, s: ShopScope) -> LoadedSettings:
        """Valid settings; each stored value the schema rejects is a warning (plan 7.2)."""
        return self._shop(s, "load").loaded

    def store_raw(self, s: ShopScope, path: str, value: object) -> None:
        """Writes a stored value without the form's check, as an old installation could have."""
        store_path(self._shop(s), path, value)

    async def revision(self, s: ShopScope) -> str:
        """Grows with every save (plan 3.2)."""
        return str(self._shop(s, "revision").revision)

    # Legal

    async def current(self, s: ShopScope) -> LegalSet | None:
        """Published terms and policy (spec 8.6)."""
        return self._shop(s, "current").legal

    # Storefront

    async def status(self, s: ShopScope) -> SalesStatus:
        """Sales are open with a brand, documents, a working bot and open sales (spec 4.4)."""
        shop = self._shop(s, "status")
        return self._sales(shop)

    def _sales(self, shop: ShopState) -> SalesStatus:
        reasons = []
        if not shop.settings.brand.name:
            reasons.append("no_brand")
        if shop.legal is None:
            reasons.append("no_documents")
        if not shop.bot_active:
            reasons.append("bot_inactive")
        if not shop.sales_open:
            reasons.append("sales_closed")
        payments = shop.settings.payments
        merchant_ok = any(payments.methods.values())
        stars_ok = payments.stars_enabled
        if not merchant_ok and not stars_ok:
            reasons.append("no_payment_method")
        open_ = not reasons
        return SalesStatus(
            can_sell_new=open_,
            can_renew=open_,
            merchant_ok=merchant_ok,
            stars_ok=stars_ok,
            reasons=tuple(reasons),
        )

    # Customers

    async def touch(self, s: ShopScope, user: TgUser, start: str | None) -> Customer:
        """Creates the customer on the first update; `ref_<code>` counts only then (spec 8.3)."""
        shop = self._shop(s, "touch")
        customer_id = shop.by_tg.get(user.id)
        if customer_id is not None:
            customer = replace(
                shop.customers[customer_id],
                username=user.username,
                first_name=user.first_name,
                language_code=user.language_code,
            )
        else:
            referrer = None
            if start and start.startswith("ref_"):
                code = start.removeprefix("ref_")
                referrer = next((c.id for c in shop.customers.values() if c.ref_code == code), None)
            customer_id = self._id("customer")
            customer = Customer(
                id=customer_id,
                tg_user_id=user.id,
                ref_code=f"r{self._counter:05d}",
                started_at=self._now,
                username=user.username,
                first_name=user.first_name,
                language_code=user.language_code,
                referred_by_id=referrer,
            )
            shop.by_tg[user.id] = customer_id
        shop.customers[customer_id] = customer
        return customer

    async def accept_terms(self, s: ShopScope, customer_id: str, docs: LegalSet) -> Customer:
        """Records the accepted editions (spec 8.6)."""
        shop = self._shop(s, "accept_terms")
        customer = replace(
            self._customer(shop, customer_id),
            terms_accepted_at=self._now,
            accepted_terms=docs.terms,
            accepted_policy=docs.policy,
        )
        shop.customers[customer_id] = customer
        return customer

    async def set_receipt_email(self, s: ShopScope, customer_id: str, email: str | None) -> None:
        """Receipt email; None clears it (spec 8.3)."""
        shop = self._shop(s, "set_receipt_email")
        customer = self._customer(shop, customer_id)
        if email is not None and ("@" not in email or " " in email.strip()):
            raise InvalidInput("Почта указана неверно.")
        shop.customers[customer_id] = replace(customer, email=email and email.strip())

    # Catalog

    async def capabilities(self, s: ShopScope) -> frozenset[str]:
        """Every capability unless the platform was built with fewer (plan 3.2)."""
        self._shop(s, "capabilities")
        return self._capabilities

    async def tariffs(
        self, s: ShopScope, customer_id: str, purpose: Purpose, subscription_id: str | None
    ) -> list[TariffGroup]:
        """Tariffs for a purpose in button order (plan 3.3)."""
        shop = self._shop(s, "tariffs")
        self._customer(shop, customer_id)
        if purpose == "new":
            return list(shop.tariffs)
        if subscription_id is None:
            raise InvalidInput("Не выбрана подписка.")
        current = self._subscription(shop, customer_id, subscription_id).tariff_id
        if purpose == "change":
            level = self._tariff(shop, current).tier_level
            return [t for t in shop.tariffs if t.tier_level != level]
        tariff = self._tariff(shop, current)
        if purpose == "extra_devices" and tariff.devices.extra_price_kop is None:
            return []
        return [tariff]

    async def trial(self, s: ShopScope, customer_id: str) -> TrialOffer | None:
        """The trial while the customer has none and no subscriptions (spec 4.4)."""
        shop = self._shop(s, "trial")
        customer = self._customer(shop, customer_id)
        days = shop.settings.trial.days
        has_subscriptions = any(owner == customer_id for owner, _ in shop.subscriptions.values())
        if days <= 0 or customer.trial_used_at is not None or has_subscriptions:
            return None
        tariff = self._trial_tariff(shop)
        return TrialOffer(days=days, device_limit=tariff.devices.included, tariff_id=tariff.id)

    @staticmethod
    def _trial_tariff(shop: ShopState) -> TariffGroup:
        return min(shop.tariffs, key=lambda t: t.tier_level)

    async def quote(self, s: ShopScope, customer_id: str, request: QuoteRequest) -> Quote:
        """Deliberately simple prices; the real formula is `vless_shopbot_core.pricing` (spec 8.5)."""
        shop = self._shop(s, "quote")
        self._customer(shop, customer_id)
        subscription = None
        if request.subscription_id is not None:
            subscription = self._subscription(shop, customer_id, request.subscription_id)
        kind: QuoteKind
        days = 0
        stars: int | None = None
        if request.purpose in ("new", "renew"):
            tariff_id = request.tariff_id or (subscription.tariff_id if subscription else None)
            tariff, option = self._option(shop, tariff_id, request.option_id)
            devices = tariff.devices.extra_price_kop or 0
            total = (option.price_kop or 0) + request.extra_devices * devices * option.months
            kind, days, stars = (
                ("purchase" if request.purpose == "new" else "renewal"),
                option.days,
                option.price_stars,
            )
        elif request.purpose == "change":
            assert subscription is not None
            old = self._tariff(shop, subscription.tariff_id)
            tariff = self._tariff(shop, request.tariff_id)
            if tariff.tier_level == old.tier_level:
                raise InvalidInput("Тарифы одного уровня не меняются.")
            if tariff.tier_level > old.tier_level:
                kind = "upgrade"
                total = max(0, self._month_price(tariff) - self._month_price(old))
            else:
                kind, total = "downgrade", 0
        else:
            assert subscription is not None
            tariff = self._tariff(shop, subscription.tariff_id)
            if tariff.devices.extra_price_kop is None:
                raise InvalidInput("Докупка устройств недоступна.")
            kind, total = "devices", tariff.devices.extra_price_kop * request.extra_devices
        quote = Quote(
            id=self._id("quote"),
            request=request,
            kind=kind,
            tariff_id=tariff.id,
            lines=(QuoteLine(kind="base", amount_kop=total),),
            total_kop=total,
            expires_at=self._now + QUOTE_TTL,
            total_stars=stars if total else None,
            grants_days=days,
            extra_devices=request.extra_devices,
            device_limit=tariff.devices.included + request.extra_devices,
        )
        shop.quotes[quote.id] = (customer_id, quote)
        return quote

    def _option(
        self, shop: ShopState, tariff_id: str | None, option_id: str | None
    ) -> tuple[TariffGroup, TariffOption]:
        for tariff in shop.tariffs:
            if tariff_id is not None and tariff.id != tariff_id:
                continue
            for option in tariff.options:
                if option.id == option_id:
                    return tariff, option
        raise NotFound("Период не найден.")

    @staticmethod
    def _month_price(tariff: TariffGroup) -> int:
        return next((o.price_kop or 0 for o in tariff.options if o.months == 1), 0)
