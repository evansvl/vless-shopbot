"""`Catalog` of standalone: engine tariffs, periods and quotes (plan 3.2, 3.3; spec 8.5).

A tariff is an available `v5_products` row shown in the bot; its periods come from the product's
`presentation.periods` or the shop's `v5_settings["periods"]`, as `Commerce.catalog` reads them.
An option id is `<product id>:<days>`.

`quote` wraps the engine's `Commerce.quote` (bonuses as `quote_with_max_bonus`, the payment
method bound as `/cabinet/api/quote` binds it): the engine checks consent, maintenance, the
subscription and its panel facts, prices the order by its rules (period discount, the largest
secondary discount, promo code, cap, bonus cap, method discount, minimum payment) and stores the
snapshot in `v5_quotes`; its fulfilment applies the order. The port translates the snapshot into
the core `Quote`, a line per amount the engine itemises, and keeps it in the snapshot under
`core`, where `stored_quote_in` reads it back for `Payments` (row 2.3). The port prices nothing
itself. Devices follow spec 3.3 in the engine (`device_pricing`, plan 10.14): a purchase or a
renewal asks for `included + extra_devices` devices, a renewal with another number changes the
running term at once (more devices are paid for its rest, fewer are not refunded), a tariff change
keeps the extra devices the new tariff sells and holds until `expires_at`, prepaid renewals
included. A purchase while the customer has subscriptions adds another one (shop_0028). Refused:

- a change its `eligibility` forbids (`tier_change_unavailable`; such tariffs are not listed);
- a change or extra devices the engine cannot value (`valuation_unknown`, for example a trial or
  a gift without a paid segment).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from vless_shopbot_core.errors import (
    Conflict,
    DomainError,
    Forbidden,
    InvalidInput,
    NotFound,
    SalesClosed,
    Stale,
    TermsRequired,
)
from vless_shopbot_core.models import (
    CAPABILITIES,
    DeviceTerms,
    Purpose,
    Quote,
    QuoteKind,
    QuoteLine,
    QuoteRequest,
    ShopScope,
    TariffGroup,
    TariffOption,
    TrialOffer,
)
from vless_shopbot_core.money.balance import stars_for_kop
from vless_shopbot_core.settings import ShopSettings
from vless_shopbot_infrastructure.commerce import subscription_display_name
from vless_shopbot_infrastructure.db import Product
from vless_shopbot_infrastructure.db import Quote as QuoteRow
from vless_shopbot_infrastructure.device_pricing import DEVICE_LIMIT

from .common import Store, kop

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from .customers import StandaloneCustomers
    from .subscriptions import StandaloneSubscriptions

__all__ = [
    "CORE_KEY",
    "STANDALONE_CAPABILITIES",
    "StandaloneCatalog",
    "StoredQuote",
    "Tariff",
    "engine_error",
    "tariff_of",
]

ENGINE_TTL = timedelta(minutes=10)
"""How long an engine quote lives (`Commerce._quote_from_verified_observation`)."""

CORE_KEY = "core"
"""Key of the core `Quote` in the engine snapshot of `v5_quotes`."""

# Standalone has no imported subscriptions to claim (plan 3.2, spec 4.10).
STANDALONE_CAPABILITIES = frozenset(CAPABILITIES) - {"claim"}
KINDS: dict[str, QuoteKind] = {
    "purchase": "purchase",
    "renew": "renewal",
    "upgrade": "upgrade",
    "downgrade": "downgrade",
    "devices": "devices",
}
_INVALID = frozenset(
    {
        "period_invalid",
        "devices_invalid",
        "tier_invalid",
        "action_invalid",
        "tier_change_unavailable",
        "subscription_required",
        "bonus_invalid",
        "credit_invalid",
        "promo_action_invalid",
        "payment_method_unavailable",
        "payment_method_required",
    }
)
_CLOSED = {"maintenance": "maintenance", "legal_not_configured": "no_documents"}
STARS_METHOD = "telegram_stars"
"""Engine payment method of stars (`CHECKOUT_PROVIDERS`)."""


@dataclass(frozen=True)
class Tariff:
    """A tariff as the core sees it, with the engine periods behind its options."""

    group: TariffGroup
    periods: tuple[tuple[str, int], ...]  # (option id, days)
    sells_devices: bool
    eligibility: Mapping[str, Any]


@dataclass(frozen=True)
class StoredQuote:
    """A stored quote as `Payments` needs it: the core model, its owner, the promo code it
    used and the engine snapshot (`basis`, `resulting_expires_at`, ...)."""

    quote: Quote
    customer_id: str
    promo_code: str | None
    snapshot: Mapping[str, Any]


@dataclass(frozen=True)
class _Plan:
    """What the engine is asked: its action and arguments, and what translation needs."""

    action: str
    arguments: dict[str, Any]
    included: int
    current_limit: int


class StandaloneCatalog:
    """Tariffs, trial and quotes of the installation (port `Catalog`)."""

    def __init__(self, store: Store, customers: StandaloneCustomers):
        self.store = store
        self.customers = customers
        self.subscriptions: StandaloneSubscriptions | None = None  # set by `store.make`

    async def capabilities(self, s: ShopScope) -> frozenset[str]:
        """Everything but `claim`: standalone has no imported subscriptions (plan 3.2)."""
        self.store.check(s)
        return STANDALONE_CAPABILITIES

    async def tariffs(
        self, s: ShopScope, customer_id: str, purpose: Purpose, subscription_id: str | None
    ) -> list[TariffGroup]:
        """Tariffs of the purpose in button order; a foreign subscription is `NotFound`."""
        self.store.check(s)
        settings = await self.store.settings()

        def work(session: Session) -> list[TariffGroup]:
            account = self.store.account_in(session, customer_id)
            available = self.tariffs_in(session, settings)
            if purpose == "new":
                return [t.group for t in available]
            if subscription_id is None:
                raise InvalidInput("Не выбрана подписка.", code="subscription_required")
            sub = self._subscriptions.row_in(session, account, subscription_id)
            current = next((t for t in available if t.group.id == sub.product_id), None)
            if purpose == "renew":
                # spec 4.4: renewal keeps the tariff; without an active one the bot's own tariffs
                return [current.group] if current else [t.group for t in available]
            if current is None:
                return []
            if purpose == "change":
                return [t.group for t in available if changeable(current, t)]
            return [current.group] if current.sells_devices else []

        return await self.store.run(work)

    async def trial(self, s: ShopScope, customer_id: str) -> TrialOffer | None:
        """The trial while the customer has none and no subscription (spec 4.4)."""
        self.store.check(s)
        settings = await self.store.settings()

        def work(session: Session) -> TrialOffer | None:
            account = self.store.account_in(session, customer_id)
            if settings.trial.days <= 0 or not self._subscriptions.trial_allowed_in(
                session, account
            ):
                return None
            product = self._subscriptions.trial_product_in(session, settings)
            if product is None:
                return None
            return TrialOffer(
                days=settings.trial.days,
                device_limit=product.included_devices,
                tariff_id=product.id,
            )

        return await self.store.run(work)

    async def quote(self, s: ShopScope, customer_id: str, request: QuoteRequest) -> Quote:
        """The engine's quote of the order, stored for the invoice, as a core `Quote` (8.5)."""
        self.store.check(s)
        settings = await self.store.settings()
        plan = await self.store.run(self._plan_in, customer_id, request, settings)
        method = await self._method(s, request)
        try:
            found = await self.store.call(
                self._engine_quote, int(customer_id), plan.arguments, method
            )
        except DomainError as error:
            raise engine_error(error) from None
        except (ArithmeticError, KeyError, TypeError, ValueError):
            # The engine cannot value the paid term (`vless_shopbot_core.pricing`, an old basis).
            raise Conflict(
                "Эту операцию сейчас не посчитать. Обратитесь в поддержку.", "valuation_unknown"
            ) from None
        # The core quote goes next to the engine's snapshot for `stored_quote_in`, its times on
        # the shop's clock; a quote whose second write failed is never shown, so never paid.
        return await self.store.run(self._keep_in, translate(found, request, plan, settings))

    # Helpers for the other store ports and for payments (row 2.3)

    def stored_quote_in(self, session: Session, customer_id: str, quote_id: str) -> StoredQuote:
        """A quote of this customer with the engine snapshot; foreign or unknown: `NotFound`.

        Expiry is the caller's to check (`Quote.expires_at`).
        """
        row = session.get(QuoteRow, quote_id)
        core = (row.snapshot or {}).get(CORE_KEY) if row is not None else None
        if row is None or core is None or str(row.account_id) != str(customer_id):
            raise NotFound("Расчёт не найден.")
        return StoredQuote(
            quote=quote_from_json(core),
            customer_id=str(row.account_id),
            promo_code=row.snapshot.get("promo_code"),
            snapshot=row.snapshot,
        )

    def tariffs_in(self, session: Session, settings: ShopSettings) -> list[Tariff]:
        """Available tariffs shown in the bot, by `sort_order` then id, with their periods."""
        periods = self.store.setting_in(session, "periods", [])
        found = []
        for product in session.scalars(select(Product).where(Product.available.is_(True))):
            presentation = product.presentation or {}
            if presentation.get("visible_bot", True) is False:
                continue
            tariff = tariff_of(product, presentation.get("periods") or periods, settings)
            if tariff.periods:
                order = (presentation.get("sort_order", product.tier_level), product.id)
                found.append((order, tariff))
        return [tariff for _, tariff in sorted(found, key=lambda item: item[0])]

    # Internals

    def _keep_in(self, session: Session, quote: Quote) -> Quote:
        """Moves the engine's times (system clock) to the shop's clock and stores the core quote.

        The engine stamps `expires_at` = moment + `ENGINE_TTL`; a start at that moment (a new
        subscription, an expired one, a tariff change) moves with it, and so does the end of a
        downgrade; a renewal of a running subscription starts at its `expires_at` and stays.
        """
        row = session.get(QuoteRow, quote.id, with_for_update=True)
        now = self.store.now()
        moment = row.expires_at - ENGINE_TTL
        shift = now - moment
        snapshot = dict(row.snapshot)
        starts = snapshot.get("starts_at")
        if starts and datetime.fromisoformat(starts) == moment:
            snapshot["starts_at"] = (moment + shift).isoformat()
            ends = snapshot.get("resulting_expires_at")
            if ends and snapshot.get("action") in ("purchase", "renew", "downgrade"):
                snapshot["resulting_expires_at"] = (
                    datetime.fromisoformat(ends) + shift
                ).isoformat()
            basis = snapshot.get("basis")
            if snapshot.get("action") == "downgrade" and isinstance(basis, dict):
                # The downgrade's new end is the active segment's end and the shift of later
                # segments (`Commerce._fulfill`): all three move together.
                moved = dict(basis)
                if moved.get("active_ends_at"):
                    ends_at = datetime.fromisoformat(moved["active_ends_at"]) + shift
                    moved["active_ends_at"] = ends_at.isoformat()
                if "future_shift_seconds" in moved:
                    moved["future_shift_seconds"] = int(
                        moved["future_shift_seconds"] + shift.total_seconds()
                    )
                if moved.get("segment_changes"):
                    # Later segments of a downgrade follow the new end of the active one.
                    moved["segment_changes"] = [
                        change
                        | {
                            key: (datetime.fromisoformat(change[key]) + shift).isoformat()
                            for key in ("starts_at", "ends_at")
                        }
                        for change in moved["segment_changes"]
                    ]
                snapshot["basis"] = moved
        row.expires_at = now + ENGINE_TTL
        ends = snapshot.get("resulting_expires_at")
        quote = replace(
            quote,
            expires_at=row.expires_at,
            resulting_expires_at=datetime.fromisoformat(ends) if ends else None,
        )
        row.snapshot = {**snapshot, CORE_KEY: quote_to_json(quote)}
        return quote

    async def _method(self, s: ShopScope, request: QuoteRequest) -> str | None:
        """The engine payment method the quote is bound to, as `/cabinet/api/quote` binds it.

        A live engine prices a paid order only for a chosen method and applies its discount:
        stars are `telegram_stars`, a merchant link is `request.merchant_method` when given, else
        the first method `MerchantGateway.methods` offers (what `Payments.open` takes without
        one). The engine itself accepts only methods enabled in its `payment_methods` row. A
        quote without a method, or with the main balance, is a preview the engine does not bind.
        """
        if request.method == "merchant" and request.merchant_method is not None:
            offered = [m.id for m in await self.store.ctx.port("merchant").methods(s)]
            if request.merchant_method not in offered:
                raise InvalidInput("Этот способ оплаты недоступен.", code="method_unavailable")
        engine = self.store.engine
        if not (engine.live or engine.scoped_payments) or request.method not in (
            "merchant",
            "stars",
        ):
            return None
        if request.method == "stars":
            return STARS_METHOD
        if request.merchant_method is not None:
            return request.merchant_method
        methods = await self.store.ctx.port("merchant").methods(s)
        if not methods:
            raise SalesClosed(("no_merchant",))
        return methods[0].id

    def _engine_quote(self, account_id: int, arguments: dict[str, Any], method: str | None):
        """`Commerce.quote` with the store's arguments; a quote without a method is a preview."""
        engine = self.store.engine
        arguments = dict(arguments)
        devices, additional = arguments.pop("devices", None), arguments.pop("additional", False)
        by_spec = arguments.pop("devices_by_spec", devices is not None)
        subscription_id = arguments.get("subscription_id")
        if subscription_id and arguments["action"] in ("renew", "upgrade", "downgrade", "devices"):
            engine._refresh_for_price(account_id, subscription_id)
        return engine._quote_from_verified_observation(
            account_id,
            **arguments,
            payment_method=method,
            method_preview=method is None,
            devices=devices,
            additional=additional,
            devices_by_spec=by_spec,
        )

    @property
    def _subscriptions(self) -> StandaloneSubscriptions:
        assert self.subscriptions is not None, "store.make links the ports"
        return self.subscriptions

    def _plan_in(
        self, session: Session, customer_id: str, request: QuoteRequest, settings: ShopSettings
    ) -> _Plan:
        account = self.store.account_in(session, customer_id)
        available = {t.group.id: t for t in self.tariffs_in(session, settings)}
        bonus = "0.00"
        if request.use_bonus:  # as `Commerce.quote_with_max_bonus`
            free = max(Decimal(0), account.bonus_balance - account.bonus_reserved)
            bonus = str(free.quantize(Decimal("0.01"), rounding=ROUND_FLOOR))
        sub = None
        if request.subscription_id is not None:
            sub = self._subscriptions.row_in(session, account, request.subscription_id)
        current = available.get(sub.product_id) if sub is not None and sub.product_id else None
        limit = (sub.devices_limit or 0) if sub is not None else 0
        if request.purpose in ("new", "renew"):
            product_id, _, days = (request.option_id or "").rpartition(":")
            tariff = available.get(product_id)
            period = (
                next((d for o, d in tariff.periods if o == request.option_id), None)
                if tariff
                else None
            )
            if (
                tariff is None
                or period is None
                or (request.tariff_id is not None and request.tariff_id != product_id)
            ):
                raise NotFound("Тариф или срок не найден.")
            if current is not None and request.purpose == "renew" and current is not tariff:
                raise InvalidInput("Продление идёт по тарифу подписки.", code="tariff_mismatch")
            action = "purchase" if request.purpose == "new" else "renew"
            extra = request.extra_devices
            if extra is None:
                # Not chosen: a renewal keeps the extra devices the tariff still sells (spec 3.3).
                devices = tariff.group.devices
                keep = max(0, limit - devices.included) if sub is not None else 0
                extra = min(keep, DEVICE_LIMIT - devices.included) if tariff.sells_devices else 0
            return _Plan(
                action,
                {
                    "product_id": product_id,
                    "period_days": period,
                    "action": action,
                    "subscription_id": request.subscription_id,
                    "bonus_amount": bonus,
                    # Spec 3.3: the included devices plus the extra ones chosen.
                    "devices": tariff.group.devices.included + extra,
                    # A purchase next to the customer's subscriptions adds one (shop_0028).
                    "additional": action == "purchase",
                },
                tariff.group.devices.included,
                limit,
            )
        if sub is None or current is None:
            raise InvalidInput("У подписки нет действующего тарифа.", code="tariff_unavailable")
        if request.purpose == "change":
            tariff = available.get(request.tariff_id or "")
            if tariff is None:
                raise NotFound("Тариф не найден.")
            if tariff.group.tier_level == current.group.tier_level:
                raise InvalidInput(
                    "Тарифы одного уровня между собой не меняются.", code="same_tier"
                )
            action = (
                "upgrade" if tariff.group.tier_level > current.group.tier_level else "downgrade"
            )
            if not changeable(current, tariff):
                raise InvalidInput(
                    "Переход на этот тариф сейчас недоступен.", code="tier_change_unavailable"
                )
            extra = 0
        else:
            tariff, action, extra = current, "devices", request.extra_devices
        return _Plan(
            action,
            {
                "product_id": tariff.group.id,
                "period_days": tariff.periods[0][1],
                "action": action,
                "subscription_id": sub.id,
                "extra_devices": extra,
                "bonus_amount": bonus,
                # The core warns before payment that fewer devices remain (spec 3.3).
                "devices_by_spec": True,
            },
            tariff.group.devices.included,
            limit,
        )


def changeable(current: Tariff, target: Tariff) -> bool:
    """Whether a subscription may move from `current` to `target` (spec 4.4): another level,
    allowed by the target's `eligibility` (`allow_upgrade`, `allow_downgrade`). Devices follow
    the change by spec 3.3 in the engine (`device_pricing.carried_devices`)."""
    old, new = current.group, target.group
    if new.tier_level == old.tier_level:
        return False
    flag = "allow_upgrade" if new.tier_level > old.tier_level else "allow_downgrade"
    return target.eligibility.get(flag, True) is not False


def tariff_of(product: Product, periods: list[dict], settings: ShopSettings) -> Tariff:
    """The core view of an engine product and its periods (`presentation_dto` prices)."""
    rate = settings.payments.stars_rate if settings.payments.stars_enabled else None
    monthly = Decimal(product.price)
    options, parsed = [], []
    for item in periods:
        try:
            days = int(item["days"])
            months = Decimal(str(item["months"]))
            discount = Decimal(str(item.get("discount_percent", "0")))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            continue
        if days <= 0 or months <= 0 or not 0 <= discount < 100:
            continue
        option_id = f"{product.id}:{days}"
        price_kop = kop(monthly * months * (1 - discount / 100))
        parsed.append((option_id, days))
        options.append(
            TariffOption(
                id=option_id,
                days=days,
                months=max(1, int(months.to_integral_value())),
                discount_percent=int(discount.to_integral_value()),
                price_kop=price_kop,
                price_stars=stars_for_kop(price_kop, rate) if rate and price_kop > 0 else None,
            )
        )
    extra = kop(product.extra_device_price) if product.extra_device_price is not None else None
    group = TariffGroup(
        id=product.id,
        title=subscription_display_name(product, product.name),
        options=tuple(options),
        devices=DeviceTerms(included=product.included_devices, extra_price_kop=extra),
        description=product.description or None,
        tier_level=product.tier_level,
    )
    eligibility = (product.presentation or {}).get("eligibility") or {}
    return Tariff(group, tuple(parsed), extra is not None and extra > 0, eligibility)


def translate(found: Mapping[str, Any], request: QuoteRequest, plan: _Plan, settings) -> Quote:
    """The core `Quote` of an engine quote: a line per amount, the rest as `minimum`."""
    kind = KINDS[found["action"]]
    total = kop(found["total"])
    lines: list[QuoteLine] = []

    def line(kind_: str, amount: int, detail: str = "") -> None:
        if amount:
            lines.append(QuoteLine(kind=kind_, amount_kop=amount, detail=detail))

    base, devices = kop(found.get("base_amount", "0")), kop(found.get("device_amount") or "0")
    midterm = kop(found.get("device_midterm_amount") or "0")
    if kind in ("purchase", "renewal"):
        lines.append(QuoteLine(kind="base", amount_kop=base - devices - midterm))
        line("devices", devices)
        line("devices_midterm", midterm)  # more devices for the rest of the term (spec 3.3)
        line("period_discount", -kop(found.get("period_discount_amount", "0")))
        source = (found.get("selected_secondary") or {}).get("source", "")
        secondary = "welcome" if source == "referral_welcome" else "discount"
        line(secondary, -kop(found.get("secondary_discount_amount", "0")), source)
        line("promo", -kop(found.get("promo_discount_amount", "0")), found.get("promo_code") or "")
    elif kind != "downgrade":
        lines.append(QuoteLine(kind="upgrade" if kind == "upgrade" else "devices", amount_kop=base))
    line("discount", -kop(found.get("payment_method_discount_amount", "0")), "payment_method")
    bonus = kop(found.get("bonus_amount", "0"))
    rest = total - sum(item.amount_kop for item in lines) + bonus
    line("minimum", rest)  # the engine's minimum payment and its rounding of components
    line("bonus", -bonus)
    limit = int(found.get("devices_limit") or 0)
    if kind == "devices":
        extra = request.extra_devices
    else:
        extra = max(0, limit - plan.included)
    warnings: tuple[str, ...] = ()
    # A limit that appears on a subscription without one (devices_limit NULL) is fewer too;
    # a new subscription has no limit to lower.
    if kind != "purchase" and limit and (not plan.current_limit or limit < plan.current_limit):
        warnings = ("device_limit_decreases",)
        if kind == "renewal" and found.get("device_change") is not None:
            warnings += ("no_refund_for_fewer_devices",)  # fewer devices at once (spec 3.3)
    stars = None
    if request.method == "stars":
        rate = settings.payments.stars_rate
        if not settings.payments.stars_enabled or rate is None:
            raise InvalidInput("Оплата звёздами сейчас недоступна.", code="stars_disabled")
        stars = stars_for_kop(total, rate) if total > 0 else None
    return Quote(
        id=found["id"],
        request=request,
        kind=kind,
        tariff_id=found["product_id"],
        lines=tuple(lines),
        total_kop=total,
        expires_at=datetime.fromisoformat(found["expires_at"]),
        total_stars=stars,
        bonus_kop=bonus,
        grants_days=int(plan.arguments["period_days"]) if kind in ("purchase", "renewal") else 0,
        extra_devices=extra,
        device_limit=limit,
        warnings=warnings,
    )


def engine_error(error: DomainError) -> DomainError:
    """The core error class of an engine refusal; the code and text stay the engine's."""
    if isinstance(error, (NotFound, InvalidInput, Conflict, Forbidden)):
        return error
    code = error.code
    if code == "not_found":
        return NotFound(error.message)
    if code in _CLOSED:
        return SalesClosed((_CLOSED[code],), error.message)
    if code == "legal_consent_required":
        return TermsRequired(error.message)
    if code == "account_blocked":
        return Forbidden(error.message, code)
    if code in ("quote_expired", "quote_stale", "legal_versions_stale"):
        return Stale(error.message, code)
    if code in _INVALID or error.status == 400:
        return InvalidInput(error.message, code)
    return Conflict(error.message, code)


# Core quotes in snapshots


def quote_to_json(quote: Quote) -> dict[str, Any]:
    value = asdict(quote)
    value["expires_at"] = quote.expires_at.isoformat()
    ends = quote.resulting_expires_at
    value["resulting_expires_at"] = ends.isoformat() if ends else None
    return value


def quote_from_json(value: Mapping[str, Any]) -> Quote:
    data = dict(value)
    data["request"] = QuoteRequest(**data["request"])
    data["lines"] = tuple(QuoteLine(**line) for line in data["lines"])
    data["warnings"] = tuple(data["warnings"])
    data["expires_at"] = datetime.fromisoformat(data["expires_at"])
    ends = data.get("resulting_expires_at")  # quotes stored before it was kept: None
    data["resulting_expires_at"] = datetime.fromisoformat(ends) if ends else None
    return Quote(**data)
