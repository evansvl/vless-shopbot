"""Fake settings, documents, storefront, directory, customers and catalog."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from ...errors import InvalidInput, NotFound
from ...models import (
    BotHandle,
    Customer,
    DeviceTerms,
    LegalSet,
    LoadedSettings,
    PaymentKind,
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
from ...money.balance import stars_for_kop
from ...money.bonuses import split_bonus
from ...money.referrals import discounted_kop, is_first_purchase, welcome_percent
from ..data import MERCHANT_MIN_KOP
from .ledgers import Ledgers
from .state import ShopState, store_path

QUOTE_TTL = timedelta(minutes=15)
# What a paid order of each quote kind is as a payment (spec 3.3 payments.kind).
ORDER_KINDS: dict[str, PaymentKind] = {
    "purchase": "purchase",
    "renewal": "renewal",
    "upgrade": "upgrade",
    "devices": "devices",
}


class ShopPorts(Ledgers):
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
        """Deliberately simple prices; the real formula is `vless_shopbot_core.pricing` (spec 8.5).

        The money parts follow the money rules: the welcome discount (`welcome_percent`) and
        bonuses (`split_bonus`), so balance and bonus contracts see real amounts.
        """
        shop = self._shop(s, "quote")
        quote = self._price(shop, customer_id, request, self._id("quote"))
        shop.quotes[quote.id] = (customer_id, quote)
        return quote

    def _price(self, shop: ShopState, customer_id: str, request: QuoteRequest, quote_id: str):
        customer = self._customer(shop, customer_id)
        subscription = None
        if request.subscription_id is not None:
            subscription = self._subscription(shop, customer_id, request.subscription_id)
            self._check_not_held(subscription)
        kind: QuoteKind
        days = 0
        settings = shop.settings
        rate = settings.payments.stars_rate if settings.payments.stars_enabled else None
        by_stars = request.method == "stars"
        if by_stars and rate is None:
            raise InvalidInput("Оплата звёздами сейчас недоступна.")
        exact: Decimal | int
        devices = 0
        extra = request.extra_devices or 0
        if request.purpose in ("new", "renew"):
            tariff_id = request.tariff_id or (subscription.tariff_id if subscription else None)
            tariff, option = self._option(shop, tariff_id, request.option_id)
            if request.extra_devices is None and subscription is not None:
                # None keeps the subscription's extra devices that the tariff still sells
                extra = self._carried(subscription.extra_devices, tariff.devices)
            devices = extra * (tariff.devices.extra_price_kop or 0) * option.months
            if by_stars:
                # spec 4.5: price_stars at the team's rate, extra devices already in rubles
                if option.price_stars is None or rate is None:
                    raise InvalidInput("Этот период звёздами не оплатить.")
                exact = Decimal(option.price_stars) * rate * 100 + devices
            else:
                exact = (option.price_kop or 0) + devices
            kind, days = ("purchase" if request.purpose == "new" else "renewal"), option.days
        elif request.purpose == "change":
            assert subscription is not None
            old = self._tariff(shop, subscription.tariff_id)
            tariff = self._tariff(shop, request.tariff_id)
            if tariff.tier_level == old.tier_level:
                raise InvalidInput("Тарифы одного уровня не меняются.")
            # spec 3.3: the extra devices stay if the new tariff sells them and they fit
            extra = self._carried(subscription.extra_devices, tariff.devices)
            if tariff.tier_level > old.tier_level:
                kind = "upgrade"
                exact = max(0, self._month_price(tariff) - self._month_price(old))
            else:
                kind, exact = "downgrade", 0
        else:
            assert subscription is not None
            tariff = self._tariff(shop, subscription.tariff_id)
            if tariff.devices.extra_price_kop is None:
                raise InvalidInput("Докупка устройств недоступна.")
            kind, exact = "devices", tariff.devices.extra_price_kop * extra
        # spec 3.3: only totals are rounded (half up); a discount line is the difference
        total = discounted_kop(exact, Decimal(0))
        main = {"upgrade": "upgrade", "devices": "devices"}.get(kind, "base")
        lines = [QuoteLine(kind=main, amount_kop=total - devices)]
        if devices:
            lines.append(QuoteLine(kind="devices", amount_kop=devices))
        if kind in ("purchase", "renewal"):
            percent = welcome_percent(
                settings.referrals,
                referred=customer.referred_by_id is not None,
                first_purchase=is_first_purchase(self._paid_kinds(shop, customer_id)),
            )
            after = discounted_kop(exact, percent)
            if after != total:
                lines.append(QuoteLine(kind="welcome", amount_kop=after - total))
                total = after
        bonus = 0
        if request.use_bonus and kind != "downgrade" and total:
            method = request.method if request.method in ("stars", "balance") else "merchant"
            try:
                split = split_bonus(
                    total,
                    self._bonus_balance(shop, customer_id),
                    settings.referrals.bonus_cap,
                    use_bonus=True,
                    method=method,
                    kind=ORDER_KINDS[kind],
                    min_payment_kop=MERCHANT_MIN_KOP,
                )
            except ValueError:
                split = None
            if split is not None:
                bonus, total = split.bonus_kop, split.payable_kop
                if bonus:
                    lines.append(QuoteLine(kind="bonus", amount_kop=-bonus))
        stars = stars_for_kop(total, rate) if by_stars and rate is not None and total else None
        if kind == "devices":
            assert subscription is not None
            limit = subscription.device_limit + extra
        else:
            limit = 0 if tariff.devices.unlimited else tariff.devices.included + extra
        warnings: tuple[str, ...] = ()
        current = subscription.device_limit if subscription is not None else None
        if current is not None and limit > 0 and (current == 0 or limit < current):
            # spec 3.3: the bot warns before payment; fewer devices at renewal, without refund
            warnings = ("device_limit_decreases",)
            if kind == "renewal" and current > 0:
                # A number paid for gets smaller; a limit that appears takes no money back
                warnings += ("no_refund_for_fewer_devices",)
        if subscription is None:
            ends = self._now + timedelta(days=days)
        elif kind == "renewal":
            ends = max(self._now, subscription.expires_at) + timedelta(days=days)
        else:
            ends = subscription.expires_at  # the fake keeps the end on a change
        return Quote(
            id=quote_id,
            request=request,
            kind=kind,
            tariff_id=tariff.id,
            lines=tuple(lines),
            total_kop=total,
            expires_at=self._now + QUOTE_TTL,
            total_stars=stars,
            bonus_kop=bonus,
            grants_days=days,
            extra_devices=extra,
            device_limit=limit,
            warnings=warnings,
            resulting_expires_at=ends,
        )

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
    def _carried(extra: int, devices: DeviceTerms) -> int:
        """Extra devices a tariff change keeps: none on a tariff without them (spec 3.3)."""
        if devices.unlimited or not devices.extra_price_kop:
            return 0
        top = min(devices.max_devices or 100, 100)
        return max(0, min(extra, top - devices.included))

    @staticmethod
    def _month_price(tariff: TariffGroup) -> int:
        return next((o.price_kop or 0 for o in tariff.options if o.months == 1), 0)
