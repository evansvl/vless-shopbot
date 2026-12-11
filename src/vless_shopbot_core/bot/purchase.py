"""Catalog, purchase, renewal, tariff change and extra devices, up to the quote (row 3.4).

Spec 3.3 (devices of a tariff, the period price), 4.4 (purchase, renewal, tariff change, extra
devices), 4.5 (bonuses, methods) and 8.3, and the steps of the current bot (`sunrise_bot.adapter`:
`products`, `periods`, `bonus_choice`, `quote`):

- «Каталог» lists the tariffs the shop can sell now; a customer with subscriptions buys another
  one next to them (plan 10.14 item 1). A tariff opens its periods with «N устройств включено,
  +X ₽/мес за каждое следующее» (spec 3.3).
- «Сколько устройств?» follows the period when the tariff sells extra devices: from the included
  number to its maximum. A renewal starts from the subscription's number, kept within the tariff;
  fewer devices are chosen here only, and the quote warns before payment (spec 3.3, plan 10.3).
- «Продлить» (`a:renew:<id>`, also the old reminder `notice:renew:<id>`) goes to the periods of
  the subscription's tariff, or lists the shop's tariffs when that one is gone (spec 4.4).
- «Повысить тариф» and «Понизить тариф» (`a:upgrade|downgrade:<id>`) list the tariffs above or
  below; a change that costs nothing (every downgrade) is confirmed without payment.
- «Докупить устройство» (`a:extra_devices:<id>`) asks how many; a purchase below the minimum
  payment is not offered and the bot says the devices can be added at renewal (plan 10.3).
- Then bonuses («Без бонусов», «Использовать допустимые бонусы») when there are any, the method
  (a merchant method or «⭐ Звёзды Telegram») and the quote: its lines by kind, warnings, the
  documents and «Оплачивая, вы принимаете пользовательское соглашение».

The seam to row 3.5: an order that needs payment ends on «Создать заказ», a menu button with the
action `CHECKOUT` and the data `{"q": <quote id>, "m": "merchant" | "stars", "mm": <merchant
method id>, "sid": <subscription id>}`; row 3.5 opens the payment (`Payments.open`) from it. An
order without payment (`total_kop` 0: a downgrade, an upgrade worth nothing, bonuses covering
everything) is confirmed here with `Payments.redeem` and opens the subscription card. `sid`, on
every button of a quote that changes a subscription, is read again before the port is asked:
a quote taken before the subscription was held is refused (`refuse_held_target`).

The main balance (row 3.10, spec 4.13): with `balance.enabled` on, or off with money left that
covers the order, the order is priced for the method «С баланса» and the step of methods is
skipped; the quote shows the balance and «С баланса» (`PAY_BALANCE`). Short of money with the
balance on, the step of methods offers how to top up, and the quote shows «Пополнить на N ₽
и оплатить» (`TOPUP_PAY`) with N from `money.balance.topup_and_pay_amount`. Which of them comes
is `money.balance.payment_route` over the port's balance, not arithmetic of the screen;
`bot.balance` handles both buttons, and a debit the port refuses for want of money
(`InsufficientFunds`) shows the topup step again. With the balance off and too little left the
order is paid by a separate invoice, as before.

The order being built travels in the data of the buttons (`Draft`); «Назад» walks back over the
steps the customer saw (`Draft.trail`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from aiogram import Router
from aiogram.types import CallbackQuery

from ..conversations import Action, OnAction, OnStable
from ..errors import Conflict, DomainError, NotFound
from ..look import stars
from ..middleware import UpdateContext
from ..models import (
    Button,
    DeviceTerms,
    Purpose,
    Quote,
    QuoteLine,
    QuoteRequest,
    Subscription,
    TariffGroup,
    TariffOption,
)
from ..money.balance import PaymentRoute, payment_route, stars_for_kop, topup_and_pay_amount
from ..money.stars import MAX_INVOICE_STARS
from ..texts import html_escape
from . import ScreenDeps
from .info import rub, section
from .subscriptions import (
    CARD,
    DOWNGRADE,
    EXTRA_DEVICES,
    RENEW,
    UPGRADE,
    refuse_held,
    show_if_held,
)
from .support import contact_rows
from .ui import card, label, moment, nav_row, plural

__all__ = [
    "CATALOG",
    "CHECKOUT",
    "DEVICE_CAP",
    "PAY_BALANCE",
    "PAY_METHOD",
    "TOPUP_PAY",
    "Draft",
    "devices_line",
    "forward",
    "register",
]

CATALOG = "catalog"
"""Menu action of «Каталог»: a new purchase from the first step."""
CHECKOUT = "checkout"
"""Menu action of «Создать заказ»; row 3.5 handles it (module docstring)."""
REDEEM = "redeem"
"""«Подтвердить» of an order without payment."""
PAY_BALANCE = "pay_balance"
"""«С баланса»: the draft's data with `q` (quote id) and `key`; `bot.balance` handles it."""
TOPUP_PAY = "topup_pay"
"""«Пополнить на N ₽ и оплатить»: data `q`, `n` (kopecks), `tm`, `mm` and `key` (`bot.balance`)."""

# Steps of an order in their order; each is also the menu action that shows it.
TARIFFS = "tariffs"
PERIODS = "periods"
DEVICE_COUNT = "device_count"
PRECHECK = "precheck"
PAY_SOURCES = "pay_sources"
PAY_METHOD = "pay_method"
QUOTE = "quote"
STEPS = (TARIFFS, PERIODS, DEVICE_COUNT, PRECHECK, PAY_SOURCES, PAY_METHOD, QUOTE)

DEVICE_CAP = 100
"""Devices of a subscription at most when the tariff sets no maximum (spec 3.3)."""
_MAX_EXTRA = 99
"""Extra devices of one order at most (`QuoteRequest.extra_devices`)."""
_PURPOSES = ("new", "renew", "change", "extra_devices")
_METHODS = ("merchant", "stars", "balance")
_TOPUP_METHODS = ("merchant", "stars")
_DIRECTIONS = ("up", "down")
_DEVICE_FORMS = ("устройство", "устройства", "устройств")
_DAY_FORMS = ("день", "дня", "дней")
_MONTH_FORMS = ("месяц", "месяца", "месяцев")
_LINE_TEXTS = {
    "base": "quote_price",
    "devices": "quote_line_devices",
    "devices_midterm": "quote_line_devices_midterm",
    "period_discount": "quote_period_discount",
    "welcome": "quote_line_welcome",
    "upgrade": "quote_line_upgrade",
    "minimum": "quote_line_minimum",
    "bonus": "quote_bonus",
}
_DISCOUNT_TEXTS = {
    source: f"quote_discount_{source}"
    for source in ("near_expiry_renewal", "renewal_campaign", "loyalty", "configured_secondary")
}
"""`QuoteLine.detail` of a secondary discount: the source the engine chose (spec 8.5)."""
_WARNINGS = {
    "device_limit_decreases": "quote_warning_fewer_devices",
    "no_refund_for_fewer_devices": "quote_warning_no_refund",
}
# Text fields of a draft and their keys in the button data.
_TEXT_FIELDS = {
    "sid": "sid",
    "direction": "d",
    "tariff": "t",
    "option": "o",
    "method": "m",
    "merchant": "mm",
    "topup": "tm",
}


@dataclass(frozen=True)
class Draft:
    """The order being built, kept in the data of the buttons (JSON, short keys)."""

    purpose: Purpose
    sid: str | None = None
    direction: str | None = None  # change: "up" or "down"
    tariff: str | None = None
    option: str | None = None
    extra: int | None = None  # new, renew: above the included; extra_devices: how many to buy
    bonus: bool = False
    method: str | None = None  # "merchant", "stars" or "balance"
    merchant: str | None = None  # merchant method id, of the order or of its topup
    topup: str | None = None  # balance short of money: "merchant" or "stars" tops it up
    trail: tuple[str, ...] = ()
    """Steps shown before this one, for «Назад»."""

    def data(self, **changes: Any) -> dict[str, Any]:
        """The button data of this draft with `changes`."""
        draft = replace(self, **changes)
        values = {
            "p": draft.purpose,
            "x": draft.extra,
            "b": draft.bonus or None,
            "tr": list(draft.trail) or None,
            **{key: getattr(draft, name) for name, key in _TEXT_FIELDS.items()},
        }
        return {key: value for key, value in values.items() if value is not None}

    @classmethod
    def of(cls, data: Mapping[str, Any]) -> Draft:
        """The draft of a button; data this module did not write is `NotFound`."""
        purpose, trail, extra = data.get("p"), data.get("tr", []), data.get("x")
        texts = {name: data.get(key) for name, key in _TEXT_FIELDS.items()}
        if (
            purpose not in _PURPOSES
            or any(value is not None and not isinstance(value, str) for value in texts.values())
            or texts["direction"] not in (None, *_DIRECTIONS)
            or texts["method"] not in (None, *_METHODS)
            or texts["topup"] not in (None, *_TOPUP_METHODS)
            or not isinstance(trail, list)
            or any(step not in STEPS for step in trail)
            or (extra is not None and (type(extra) is not int or not 0 <= extra <= _MAX_EXTRA))
            or not isinstance(data.get("b", False), bool)
            or (purpose != "new") != (texts["sid"] is not None)
        ):
            raise NotFound()
        return cls(purpose, extra=extra, bonus=data.get("b", False), trail=tuple(trail), **texts)


Renderer = Callable[[UpdateContext, Draft], Awaitable["Draft | None"]]
"""A step: shows its screen and returns None, or returns the draft to go on without a screen."""


def register(router: Router, deps: ScreenDeps) -> None:
    """The catalog and the order steps; the stable buttons of the card and the reminders."""
    screens = Router(name="purchase")
    callbacks = screens.callback_query
    callbacks.register(on_catalog, OnAction(CATALOG))
    callbacks.register(on_step, OnAction(*STEPS))
    callbacks.register(_Redeem(deps).on_redeem, OnAction(REDEEM))
    callbacks.register(on_renew, OnStable(RENEW, owner="subscription"))
    callbacks.register(on_change, OnStable(UPGRADE, DOWNGRADE, owner="subscription"))
    callbacks.register(on_extra_devices, OnStable(EXTRA_DEVICES, owner="subscription"))
    router.include_router(screens)


# Handlers


async def on_catalog(query: CallbackQuery, ctx: UpdateContext) -> None:
    await forward(ctx, Draft("new"), TARIFFS)


async def on_step(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    await forward(ctx, Draft.of(action.data), action.name)


# A held subscription (row 3.8) gets its held card from the stable buttons of an older card
# or a reminder; a link rotation does not stop a purchase.


async def on_renew(query: CallbackQuery, ctx: UpdateContext, subject: Subscription) -> None:
    if not await show_if_held(ctx, subject):
        await forward(ctx, Draft("renew", sid=subject.id), TARIFFS)


async def on_change(
    query: CallbackQuery, ctx: UpdateContext, action: Action, subject: Subscription
) -> None:
    direction = "up" if action.name == UPGRADE else "down"
    if not await show_if_held(ctx, subject):
        await forward(ctx, Draft("change", sid=subject.id, direction=direction), TARIFFS)


async def on_extra_devices(query: CallbackQuery, ctx: UpdateContext, subject: Subscription) -> None:
    if not await show_if_held(ctx, subject):
        await forward(ctx, Draft("extra_devices", sid=subject.id), DEVICE_COUNT)


class _Redeem:
    def __init__(self, deps: ScreenDeps):
        self.deps = deps

    async def on_redeem(self, query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        """«Подтвердить»: an order without payment, then the subscription card (spec 4.4)."""
        quote_id, request_key = action.data.get("q"), action.data.get("key")
        if not isinstance(quote_id, str) or not isinstance(request_key, str):
            raise NotFound()
        customer_id = _customer_id(ctx)
        await refuse_held_target(ctx, action.data)
        # The key of the quote screen: a second tap sends the same request (spec 8.5).
        settled = await ctx.backends.payments.redeem(ctx.scope, customer_id, quote_id, request_key)
        found = None
        if settled.subscription_id is not None:
            found = await ctx.backends.subscriptions.get(
                ctx.scope, customer_id, settled.subscription_id
            )
        views = self.deps.views
        if found is not None and CARD in views:
            await views[CARD](ctx, found)
        elif "main" in views:
            await views["main"](ctx)


# Steps


async def forward(ctx: UpdateContext, draft: Draft, step: str) -> None:
    """Shows `step`, or the first step after it that has a screen for this order."""
    current: Draft | None = draft
    for name in STEPS[STEPS.index(step) :]:
        assert current is not None
        current = await _RENDERERS[name](ctx, current)
        if current is None:
            return
    raise AssertionError("the quote step always shows a screen")


async def _tariffs_step(ctx: UpdateContext, draft: Draft) -> Draft | None:
    """«Выберите тариф»: the tariffs of a purchase, a renewal without its tariff or a change."""
    if draft.purpose == "extra_devices":
        return draft
    status = await ctx.backends.storefront.status(ctx.scope)
    tariffs: list[TariffGroup] = []
    if draft.purpose == "new":
        if status.can_sell_new:
            tariffs = await _tariffs(ctx, draft)
    elif draft.purpose == "renew":
        await _subscription(ctx, draft)
        if status.can_renew:
            tariffs = await _tariffs(ctx, draft)
        if len(tariffs) == 1:
            return replace(draft, tariff=tariffs[0].id)
    else:
        tariffs = await _change_targets(ctx, draft)
    texts = ctx.texts
    text = f"<b>{label('catalog_heading', texts('catalog_title'))}</b>"
    if not tariffs:
        text += f"\n\n{texts('catalog_empty')}"
    rows = [
        [
            ctx.button(
                label("tariff", tariff.title),
                PERIODS,
                **draft.data(tariff=tariff.id, trail=(*draft.trail, TARIFFS)),
            )
        ]
        for tariff in tariffs
    ]
    rows.append(_nav(ctx, draft))
    await ctx.show(text, rows)
    return None


async def _periods_step(ctx: UpdateContext, draft: Draft) -> Draft | None:
    """«Выберите период»: the tariff, its devices (spec 3.3) and its periods with prices."""
    if draft.purpose not in ("new", "renew"):
        return draft
    tariff = await _tariff(ctx, draft)
    if tariff is None:
        await _unavailable(ctx, draft)
        return None
    texts = ctx.texts
    parts = [
        f"<b>{texts('periods_title')}</b>",
        texts("periods_notice"),
        html_escape(tariff.title),
    ]
    if tariff.description:
        parts.append(html_escape(tariff.description))
    parts.append(devices_line(texts, tariff.devices, stars_rate=_stars_only_rate(ctx, tariff)))
    buttons = [
        ctx.button(
            label("period", _period_label(ctx, option)),
            DEVICE_COUNT,
            **draft.data(option=option.id, trail=(*draft.trail, PERIODS)),
        )
        for option in tariff.options
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    rows.append(_nav(ctx, draft))
    await ctx.show("\n\n".join(parts), rows)
    return None


async def _device_count_step(ctx: UpdateContext, draft: Draft) -> Draft | None:
    """«Сколько устройств?»: a stepper from the included number to the tariff's maximum."""
    if draft.purpose == "change":
        return draft
    if draft.purpose == "extra_devices":
        return await _devices_to_buy(ctx, draft)
    tariff = await _tariff(ctx, draft)
    if tariff is None:
        await _unavailable(ctx, draft)
        return None
    terms = tariff.devices
    top = _maximum(terms)
    if not _sells_devices(terms):
        # Nothing to choose: a purchase gets the included devices, a renewal what fits.
        return replace(draft, extra=None)
    if draft.extra is not None:
        total = terms.included + draft.extra
    elif draft.purpose == "renew":
        # Spec 3.3: the subscription's number by default, within the tariff.
        total = (await _subscription(ctx, draft)).device_limit
    else:
        total = terms.included
    total = min(max(total, terms.included), top)
    texts = ctx.texts
    body = (
        f"{devices_line(texts, terms, stars_rate=_stars_only_rate(ctx, tariff))}\n\n"
        f"{texts('devices_choice_body', n=total)}"
    )
    text = card("devices_heading", texts("devices_choice_title"), body)
    rows = _stepper(ctx, draft, total - terms.included, 0, top - terms.included)
    rows.append(_nav(ctx, draft))
    await ctx.show(text, rows)
    return None


async def _devices_to_buy(ctx: UpdateContext, draft: Draft) -> Draft | None:
    """«Сколько устройств докупить?» for a running subscription with a device limit."""
    subscription = await _subscription(ctx, draft)
    texts = ctx.texts
    tariff = await _devices_tariff(ctx, draft, subscription)
    if tariff is None:
        text = card("devices_heading", texts("devices_title"), texts("devices_unavailable"))
        await ctx.show(text, [_nav(ctx, draft)])
        return None
    room = _maximum(tariff.devices) - subscription.device_limit
    if room < 1:
        text = card("devices_heading", texts("devices_title"), texts("devices_max_reached"))
        await ctx.show(text, [_nav(ctx, draft)])
        return None
    count = min(max(draft.extra or 1, 1), room)
    body = (
        f"{devices_line(texts, tariff.devices, stars_rate=_stars_only_rate(ctx, tariff))}\n\n"
        f"{texts('devices_buy_body', limit=subscription.device_limit, n=count)}"
    )
    text = card("devices_heading", texts("devices_buy_title"), body)
    rows = _stepper(ctx, draft, count, 1, room)
    rows.append(_nav(ctx, draft))
    await ctx.show(text, rows)
    return None


async def _precheck_step(ctx: UpdateContext, draft: Draft) -> Draft | None:
    """Before bonuses and the method: a change that costs nothing is confirmed at once, and
    devices below the minimum payment are not offered (spec 3.3, 4.4)."""
    if draft.purpose not in ("change", "extra_devices"):
        return draft
    try:
        quote = await _quote(ctx, draft)
    except Conflict as error:
        if error.code != "devices_below_minimum":
            raise
        await _below_minimum(ctx, draft)
        return None
    if quote.total_kop == 0:
        await show_quote(ctx, draft, quote)
        return None
    return draft


async def _pay_sources_step(ctx: UpdateContext, draft: Draft) -> Draft | None:
    """«Источники оплаты»: with bonuses on the account, use them or not (spec 4.5)."""
    if "bonuses" not in await ctx.backends.catalog.capabilities(ctx.scope):
        return replace(draft, bonus=False)
    account = await ctx.backends.balance.account(ctx.scope, _customer_id(ctx))
    if account.bonus_balance_kop <= 0:
        return replace(draft, bonus=False)
    texts = ctx.texts
    body = (
        f"{texts('payment_sources_bonus', amount=rub(account.bonus_balance_kop))}\n\n"
        f"{texts('payment_sources_promo')}"
    )
    trail = (*draft.trail, PAY_SOURCES)
    rows = [
        [
            ctx.button(
                label("without_bonus", texts("button_without_bonus")),
                PAY_METHOD,
                **draft.data(bonus=False, trail=trail),
            )
        ],
        [
            ctx.button(
                label("bonus_max", texts("button_bonus_max")),
                PAY_METHOD,
                **draft.data(bonus=True, trail=trail),
            )
        ],
        _nav(ctx, draft),
    ]
    await ctx.show(card("payment_sources_heading", texts("payment_sources_title"), body), rows)
    return None


async def _pay_method_step(ctx: UpdateContext, draft: Draft) -> Draft | None:
    """«Способ оплаты»: the merchant's methods and «⭐ Звёзды Telegram» (spec 8.3)."""
    texts, scope = ctx.texts, ctx.scope
    status = await ctx.backends.storefront.status(scope)
    if draft.purpose == "extra_devices":
        tariff = await _devices_tariff(ctx, draft, await _subscription(ctx, draft))
    else:
        tariff = await _tariff(ctx, draft)
    # Spec 4.4: by link with a ruble price, for stars with a price in stars; a period has its
    # own prices, a tariff change and extra devices follow the tariff's.
    if draft.purpose in ("new", "renew"):
        option = _option(tariff, draft) if tariff is not None else None
        prices = [option] if option is not None else []
    else:
        prices = list(tariff.options) if tariff is not None else []
    if not prices:
        await _unavailable(ctx, draft)
        return None
    by_link = any(price.price_kop is not None for price in prices)
    by_stars = any(price.price_stars is not None for price in prices)
    trail = (*draft.trail, PAY_METHOD)
    rows: list[list[Button]] = []
    route = await _balance_route(ctx, draft) if by_link else None
    if route is not None and route.route != "topup_and_pay":
        return replace(draft, method="balance", merchant=None, topup=None)
    if route is not None:
        await _topup_methods(ctx, draft, trail, route.shortfall_kop)
        return None
    if ctx.settings.balance.enabled and by_stars:
        # Spec 4.13: with the balance on orders are paid only from it, and it pays rubles. A
        # tariff priced only in stars has no rule yet (owner question, review B3): the
        # customer is told so and sent to support, never offered «Звёзды Telegram» that
        # `Payments.open` refuses.
        body = texts("payment_stars_only")
        rows = [*contact_rows(ctx), _nav(ctx, draft)]
        await ctx.show(card("payment_method_heading", texts("payment_method_title"), body), rows)
        return None
    if status.merchant_ok and by_link:
        for method in await ctx.backends.merchant.methods(scope):
            data = draft.data(method="merchant", merchant=method.id, trail=trail)
            rows.append([ctx.button(method.title, QUOTE, **data)])
    payments = ctx.settings.payments
    above: int | None = None
    if payments.stars_enabled and payments.stars_rate is not None and status.stars_ok and by_stars:
        above = await _stars_above_invoice(ctx, draft)
        if above is None:
            data = draft.data(method="stars", merchant=None, trail=trail)
            rows.append([ctx.button(label("stars", texts("pay_stars")), QUOTE, **data)])
    body = _methods_body(ctx, rows, above)
    rows.append(_nav(ctx, draft))
    await ctx.show(card("payment_method_heading", texts("payment_method_title"), body), rows)
    return None


async def _stars_above_invoice(ctx: UpdateContext, draft: Draft) -> int | None:
    """Stars of the order when one Telegram invoice cannot take them, else None.

    `Payments.open` refuses such an order (`stars_invoice_limit`), so stars are not offered.
    A quote the port refuses here is refused again on the quote step, as before.
    """
    try:
        quote = await _quote(ctx, replace(draft, method="stars", merchant=None, topup=None))
    except DomainError:
        return None
    total = quote.total_stars
    return total if total is not None and total > MAX_INVOICE_STARS else None


def _methods_body(ctx: UpdateContext, rows: list[list[Button]], above: int | None) -> str:
    """«Выберите способ оплаты», why stars are missing when the order is above one invoice
    of stars (`above`), and the note when no method is left."""
    texts = ctx.texts
    body = texts("payment_method_body")
    if above is not None:
        limit = texts("payment_stars_limit", limit=stars(MAX_INVOICE_STARS), stars=stars(above))
        body += f"\n\n{limit}"
    if not rows:
        none = "payment_methods_other_none" if above is not None else "payment_methods_none"
        body += f"\n\n{texts(none)}"
    return body


async def _quote_step(ctx: UpdateContext, draft: Draft) -> Draft | None:
    """«Проверьте заказ» for the chosen method."""
    if draft.method is None:
        raise NotFound()
    stale_balance = ctx.settings.balance.enabled and draft.method != "balance"
    # A method button from before the balance was turned on: with it on, orders are paid only
    # from the balance (spec 4.13). A merchant method the shop no longer offers is not quoted
    # either (as the current bot). The step of methods decides again; the trail loses that
    # step: the step adds it again, as when it is reached by «Продолжить».
    if stale_balance or (draft.method == "merchant" and not await _offered(ctx, draft.merchant)):
        trail = draft.trail[:-1] if draft.trail and draft.trail[-1] == PAY_METHOD else draft.trail
        again = replace(draft, method=None, merchant=None, topup=None, trail=trail)
        await forward(ctx, again, PAY_METHOD)
        return None
    try:
        quote = await _quote(ctx, draft)
    except Conflict as error:
        if error.code != "devices_below_minimum":
            raise
        await _below_minimum(ctx, draft)
        return None
    if draft.method == "stars" and (quote.total_stars or 0) > MAX_INVOICE_STARS:
        # A stars button from before the order grew above one invoice: `Payments.open` would
        # refuse it, so the step of methods decides again and says why.
        await forward(ctx, replace(draft, method=None, merchant=None, topup=None), PAY_METHOD)
        return None
    await show_quote(ctx, draft, quote)
    return None


async def _offered(ctx: UpdateContext, method_id: str | None) -> bool:
    """Whether the step of methods offers this merchant method now."""
    if not (await ctx.backends.storefront.status(ctx.scope)).merchant_ok:
        return False
    return any(method.id == method_id for method in await ctx.backends.merchant.methods(ctx.scope))


async def _balance_route(ctx: UpdateContext, draft: Draft) -> PaymentRoute | None:
    """How the balance pays this order, or None when it is paid by a separate invoice.

    Spec 4.13: with the balance on only from it, short of money «Пополнить на N ₽
    и оплатить»; off, from the money left when it covers the order.
    """
    enabled = ctx.settings.balance.enabled
    account = await ctx.backends.balance.account(ctx.scope, _customer_id(ctx))
    if not enabled and account.balance_kop <= 0:
        return None
    quote = await _quote(ctx, replace(draft, method="balance", merchant=None, topup=None))
    route = payment_route(quote.total_kop, account.balance_kop, balance_enabled=enabled)
    return None if route.route == "invoice" else route


async def _topup_methods(
    ctx: UpdateContext, draft: Draft, trail: tuple[str, ...], shortfall_kop: int
) -> None:
    """The balance is short: how to top it up; the order is then paid from it (spec 4.13)."""
    texts, scope = ctx.texts, ctx.scope
    status = await ctx.backends.storefront.status(scope)
    account = await ctx.backends.balance.account(scope, _customer_id(ctx))
    rows: list[list[Button]] = []
    common = {"method": "balance", "trail": trail}
    if status.merchant_ok:
        for method in await ctx.backends.merchant.methods(scope):
            data = draft.data(topup="merchant", merchant=method.id, **common)
            rows.append([ctx.button(method.title, QUOTE, **data)])
    payments = ctx.settings.payments
    rate = payments.stars_rate
    above: int | None = None
    if payments.stars_enabled and rate is not None and status.stars_ok:
        # One Telegram invoice asks at most this many stars (review B5).
        needed = stars_for_kop(shortfall_kop, rate)
        if needed <= MAX_INVOICE_STARS:
            data = draft.data(topup="stars", merchant=None, **common)
            rows.append([ctx.button(label("stars", texts("pay_stars")), QUOTE, **data)])
        else:
            above = needed
    balance = label("quote_balance", texts("balance_amount", amount=rub(account.balance_kop)))
    body = f"{balance}\n\n{_methods_body(ctx, rows, above)}"
    rows.append(_nav(ctx, draft))
    await ctx.show(card("payment_method_heading", texts("payment_method_title"), body), rows)


_RENDERERS: dict[str, Renderer] = {
    TARIFFS: _tariffs_step,
    PERIODS: _periods_step,
    DEVICE_COUNT: _device_count_step,
    PRECHECK: _precheck_step,
    PAY_SOURCES: _pay_sources_step,
    PAY_METHOD: _pay_method_step,
    QUOTE: _quote_step,
}


# The quote


async def show_quote(ctx: UpdateContext, draft: Draft, quote: Quote) -> None:
    """The order: target, period, lines by kind, total, devices, dates, warnings, documents."""
    texts = ctx.texts
    subscription = await _subscription(ctx, draft) if draft.sid is not None else None
    by_stars = draft.method == "stars" and quote.total_stars is not None
    total = f"{quote.total_stars} ⭐" if by_stars else rub(quote.total_kop)
    period = (
        f"{quote.grants_days} {plural(quote.grants_days, _DAY_FORMS)}"
        if quote.kind in ("purchase", "renewal")
        else texts("quote_remaining_term")
    )
    devices = quote.device_limit or texts("devices_unlimited")
    lines = [
        section("quote_target", texts("quote_target"), _target(ctx, subscription)),
        section("quote_period", texts("quote_period"), period),
        *(_line(ctx, line) for line in quote.lines if not _method_discount(line)),
        section("quote_total", texts("quote_total"), total),
        section("quote_devices", texts("quote_devices"), devices),
    ]
    ends = _resulting_end(ctx, quote, subscription)
    if ends is not None:
        lines.append(section("quote_expiry", texts("quote_expiry"), moment(ctx, ends)))
    lines.append(section("quote_validity", texts("quote_validity"), moment(ctx, quote.expires_at)))
    parts = ["\n".join(lines)]
    warnings = [
        label("quote_warning", _warning(ctx, code, quote))
        for code in quote.warnings
        if code in _WARNINGS
    ]
    if warnings:
        parts.append("\n".join(warnings))
    rows: list[list[Button]] = []
    back = draft
    from_balance = draft.method == "balance"
    if quote.total_kop > 0 or (not from_balance and bool(quote.total_stars)):
        method = await _method_title(ctx, draft)
        discount = sum(line.amount_kop for line in quote.lines if _method_discount(line))
        parts.append(texts("quote_payment_method", method=method, amount=rub(discount)))
        pay: Button | None = None
        if from_balance:
            pay = await _balance_button(ctx, draft, quote, parts)
            if pay is None:
                # The balance changed since the step of methods: that step decides again.
                await forward(
                    ctx, replace(draft, method=None, merchant=None, topup=None), PAY_METHOD
                )
                return
        legal = await ctx.backends.legal.current(ctx.scope)
        if legal is not None:
            # Plan 10.13 item 2: without documents the shop sells without the consent line
            parts.append(texts("checkout_legal"))
        if pay is None:
            # The request key makes a second tap of this button show the same order (row 3.5).
            key = ctx.request_key(CHECKOUT)
            checkout: dict[str, Any] = {"q": quote.id, "m": draft.method, "key": key}
            if draft.merchant is not None:
                checkout["mm"] = draft.merchant
            if draft.sid is not None:
                checkout["sid"] = draft.sid
            create = label("checkout", texts("button_create_order"))
            pay = ctx.button(create, CHECKOUT, style="success", **checkout)
        rows.append([pay])
        if draft.trail and draft.trail[-1] == PAY_METHOD:
            # As the current bot: «Изменить способ оплаты», and «Назад» skips the methods.
            back = replace(draft, trail=draft.trail[:-1])
            change = label("without_bonus", texts("button_change_method"))
            rows.append([ctx.button(change, PAY_METHOD, **back.data())])
        if legal is not None:
            rows.append([ctx.link_button(label("terms", texts("button_terms")), legal.terms.url)])
            rows.append(
                [ctx.link_button(label("policy", texts("button_policy")), legal.policy.url)]
            )
    else:
        confirm = label("checkout", texts("button_confirm_order"))
        data = {"q": quote.id, "key": ctx.request_key(REDEEM)}
        if draft.sid is not None:
            data["sid"] = draft.sid
        rows.append([ctx.button(confirm, REDEEM, style="success", **data)])
    rows.append(_nav(ctx, back))
    await ctx.show(card("quote_heading", texts("quote_title"), "\n\n".join(parts)), rows)


async def _balance_button(
    ctx: UpdateContext, draft: Draft, quote: Quote, parts: list[str]
) -> Button | None:
    """«С баланса», or «Пополнить на N ₽ и оплатить» with the topup method of the draft; None
    when neither fits the balance now (spec 4.13). Adds the balance line to `parts`."""
    texts, scope = ctx.texts, ctx.scope
    enabled = ctx.settings.balance.enabled
    account = await ctx.backends.balance.account(scope, _customer_id(ctx))
    parts.append(label("quote_balance", texts("balance_amount", amount=rub(account.balance_kop))))
    route = payment_route(quote.total_kop, account.balance_kop, balance_enabled=enabled)
    if route.route == "balance":
        # The request key makes a second tap or a repeated update pay once (spec 8.5).
        data = {**draft.data(), "q": quote.id, "key": ctx.request_key(PAY_BALANCE)}
        pay = label("balance", texts("button_pay_balance"))
        return ctx.button(pay, PAY_BALANCE, style="success", **data)
    if route.route != "topup_and_pay" or draft.topup not in _TOPUP_METHODS:
        return None
    minimum = 0
    if draft.topup == "merchant":
        methods = await ctx.backends.merchant.methods(scope)
        found = next((m for m in methods if m.id == draft.merchant), None)
        if found is None:
            return None
        minimum = found.min_kop
    amount = topup_and_pay_amount(
        route.shortfall_kop,
        "stars" if draft.topup == "stars" else "merchant",
        min_payment_kop=ctx.settings.payments.min_payment_kop,
        merchant_min_kop=minimum,
    )
    data: dict[str, Any] = {
        "q": quote.id,
        "n": amount,
        "tm": draft.topup,
        "key": ctx.request_key(TOPUP_PAY),
    }
    if draft.topup == "merchant":
        data["mm"] = draft.merchant
    text = label("topup", texts("button_topup_and_pay", amount=rub(amount)))
    return ctx.button(text, TOPUP_PAY, style="success", **data)


def _method_discount(line: QuoteLine) -> bool:
    return line.kind == "discount" and line.detail == "payment_method"


async def _method_title(ctx: UpdateContext, draft: Draft) -> str:
    """«Звёзды Telegram» or the merchant method's title, as on the method buttons."""
    if draft.method == "stars":
        return ctx.texts("pay_stars")
    if draft.method == "balance":
        return ctx.texts("button_pay_balance")
    methods = await ctx.backends.merchant.methods(ctx.scope)
    return next((m.title for m in methods if m.id == draft.merchant), draft.merchant or "")


def _line(ctx: UpdateContext, line: QuoteLine) -> str:
    """One line of the quote, its label by `kind` (spec 8.5)."""
    texts = ctx.texts
    if line.kind == "promo" and line.detail:
        title = texts("quote_line_promo", code=line.detail)
    elif line.kind == "discount":
        # The secondary discount the port chose, named by its source as the old bot named it
        # (plan 10.16, Б4); an unknown source stays «Другие скидки». The method discount is in
        # the method line, not here.
        title = texts(_DISCOUNT_TEXTS.get(line.detail, "quote_other_discounts"))
    elif line.kind == "promo":
        title = texts("quote_discount")
    else:
        title = texts(_LINE_TEXTS.get(line.kind, "quote_line_other"))
    if line.kind == "bonus":
        icon = "quote_bonus"
    else:
        icon = "quote_discount" if line.amount_kop < 0 else "quote_price"
    return section(icon, title, rub(line.amount_kop))


def _warning(ctx: UpdateContext, code: str, quote: Quote) -> str:
    if code == "device_limit_decreases":
        return ctx.texts(_WARNINGS[code], n=quote.device_limit)
    return ctx.texts(_WARNINGS[code])


def _target(ctx: UpdateContext, subscription: Subscription | None) -> str:
    if subscription is None:
        return ctx.texts("quote_new_subscription")
    return subscription.name or ctx.texts("subscription_number", n=subscription.seq)


def _resulting_end(
    ctx: UpdateContext, quote: Quote, subscription: Subscription | None
) -> datetime | None:
    """When the subscription ends after the order: the backend's when it says (a downgrade
    recomputes the rest of the term, spec 4.4), else counted from the subscription."""
    if quote.resulting_expires_at is not None:
        return quote.resulting_expires_at
    if quote.kind == "purchase":
        return ctx.now() + timedelta(days=quote.grants_days)
    if subscription is None or quote.kind == "downgrade":
        return None
    if quote.kind == "renewal":
        return max(ctx.now(), subscription.expires_at) + timedelta(days=quote.grants_days)
    return subscription.expires_at


# Helpers


def devices_line(
    texts: Callable[..., str], terms: DeviceTerms, *, stars_rate: Decimal | None = None
) -> str:
    """«4 устройства включено, +50 ₽/мес за каждое следующее» (spec 3.3).

    `stars_rate` is given for a tariff sold only for stars: the price of a device is shown in
    stars at that rate, rounded up (spec 3.3, 4.5).
    """
    if terms.unlimited:
        return texts("tariff_devices_unlimited")
    devices = {
        "devices": terms.included,
        "devices_text": f"{terms.included} {plural(terms.included, _DEVICE_FORMS)}",
    }
    if not _sells_devices(terms) or terms.extra_price_kop is None:
        return texts("tariff_devices_included", **devices)
    if stars_rate is not None:
        amount = f"{stars_for_kop(terms.extra_price_kop, stars_rate)} ⭐"
    else:
        amount = rub(terms.extra_price_kop).replace(",00 ₽", " ₽")
    return texts("tariff_devices_extra", amount=amount, **devices)


def _stars_only_rate(ctx: UpdateContext, tariff: TariffGroup) -> Decimal | None:
    """The stars rate when the tariff has no ruble price (spec 3.3: «+20 ⭐/мес»)."""
    payments = ctx.settings.payments
    if not tariff.options or any(option.price_kop is not None for option in tariff.options):
        return None
    return payments.stars_rate if payments.stars_enabled else None


def _sells_devices(terms: DeviceTerms) -> bool:
    """Extra devices are sold: a limit, a price above zero and room above the included."""
    return (
        not terms.unlimited
        and (terms.extra_price_kop or 0) > 0
        and _maximum(terms) > terms.included
    )


def _maximum(terms: DeviceTerms) -> int:
    return min(terms.max_devices or DEVICE_CAP, DEVICE_CAP)


def _period_label(ctx: UpdateContext, option: TariffOption) -> str:
    """«1 месяц (30 дней) · скидка 10% · 267,30 ₽», as the current bot labels a period."""
    text = f"{option.days} {plural(option.days, _DAY_FORMS)}"
    if option.months > 0:
        text = f"{option.months} {plural(option.months, _MONTH_FORMS)} ({text})"
    if option.discount_percent > 0:
        text += f" · {ctx.texts('period_discount', percent=option.discount_percent)}"
    # A negative price is no price: the quote prices the order, as in the current bot.
    if option.price_kop is not None and option.price_kop >= 0:
        return f"{text} · {rub(option.price_kop)}"
    if option.price_stars is not None and option.price_stars >= 0:
        return f"{text} · {option.price_stars} ⭐"
    return f"{text} · {ctx.texts('period_price_pending')}"


def _stepper(
    ctx: UpdateContext, draft: Draft, value: int, low: int, high: int
) -> list[list[Button]]:
    """«➖ Меньше», «➕ Больше» and «▶️ Продолжить» for a number from `low` to `high`."""
    texts = ctx.texts
    steps = []
    if value > low:
        fewer = label("fewer", texts("button_fewer"))
        steps.append(ctx.button(fewer, DEVICE_COUNT, **draft.data(extra=value - 1)))
    if value < high:
        more = label("more", texts("button_more"))
        steps.append(ctx.button(more, DEVICE_COUNT, **draft.data(extra=value + 1)))
    go = ctx.button(
        label("continue", texts("button_continue")),
        PRECHECK,
        style="primary",
        **draft.data(extra=value, trail=(*draft.trail, DEVICE_COUNT)),
    )
    return [row for row in (steps, [go]) if row]


def _nav(ctx: UpdateContext, draft: Draft) -> list[Button]:
    """«Назад» to the step before, or where the order started; «Главное меню»."""
    if draft.trail:
        return nav_row(ctx, draft.trail[-1], **draft.data(trail=draft.trail[:-1]))
    if draft.sid is not None:
        return nav_row(ctx, CARD, sid=draft.sid)
    return nav_row(ctx)


async def _unavailable(ctx: UpdateContext, draft: Draft) -> None:
    texts = ctx.texts
    text = card("error_heading", texts("product_unavailable_title"), texts("product_unavailable"))
    await ctx.show(text, [nav_row(ctx, TARIFFS, **draft.data(trail=()))])


async def _below_minimum(ctx: UpdateContext, draft: Draft) -> None:
    """Spec 3.3: devices cheaper than the minimum payment are added at renewal instead."""
    texts = ctx.texts
    if draft.sid is None:
        raise NotFound()
    renew = ctx.stable_button(label("renew", texts("button_renew")), RENEW, draft.sid)
    text = card("devices_heading", texts("devices_title"), texts("devices_below_minimum"))
    await ctx.show(text, [[renew], _nav(ctx, draft)])


def _customer_id(ctx: UpdateContext) -> str:
    if ctx.customer is None:
        raise NotFound()
    return ctx.customer.id


async def _subscription(ctx: UpdateContext, draft: Draft) -> Subscription:
    """The customer's subscription of the order; another customer's is `NotFound`, a held
    one is refused (an order started before the hold, row 3.8)."""
    if draft.sid is None:
        raise NotFound()
    return await _own_subscription(ctx, draft.sid)


async def _own_subscription(ctx: UpdateContext, sid: str) -> Subscription:
    found = await ctx.backends.subscriptions.get(ctx.scope, _customer_id(ctx), sid)
    if found is None:
        raise NotFound()
    return refuse_held(ctx, found)


async def refuse_held_target(ctx: UpdateContext, data: Mapping[str, Any]) -> None:
    """Re-reads the subscription a quote button changes and refuses it when held: a quote
    taken before the hold must not reach the port (re-audit of 87e52e7)."""
    sid = data.get("sid")
    if sid is None:
        return
    if not isinstance(sid, str):
        raise NotFound()
    await _own_subscription(ctx, sid)


async def _tariffs(ctx: UpdateContext, draft: Draft) -> list[TariffGroup]:
    return await ctx.backends.catalog.tariffs(
        ctx.scope,
        _customer_id(ctx),
        draft.purpose,  # type: ignore[arg-type]
        draft.sid,
    )


async def _tariff(ctx: UpdateContext, draft: Draft) -> TariffGroup | None:
    """The tariff of the order among those the shop sells for its purpose now."""
    if draft.tariff is None:
        return None
    return next((t for t in await _tariffs(ctx, draft) if t.id == draft.tariff), None)


def _option(tariff: TariffGroup, draft: Draft) -> TariffOption | None:
    return next((o for o in tariff.options if o.id == draft.option), None)


async def _change_targets(ctx: UpdateContext, draft: Draft) -> list[TariffGroup]:
    """Tariffs above (`up`) or below the subscription's, as the card decides (row 3.3)."""
    subscription = await _subscription(ctx, draft)
    scope, customer_id = ctx.scope, _customer_id(ctx)
    catalog = ctx.backends.catalog
    if subscription.status != "active" or subscription.tariff_id is None:
        return []
    if "tariff_change" not in await catalog.capabilities(scope):
        return []
    tariffs = await catalog.tariffs(scope, customer_id, "new", None)
    current = next((t for t in tariffs if t.id == subscription.tariff_id), None)
    if current is None:
        return []
    up = draft.direction == "up"
    return [
        t
        for t in await catalog.tariffs(scope, customer_id, "change", subscription.id)
        if (t.tier_level > current.tier_level if up else t.tier_level < current.tier_level)
    ]


async def _devices_tariff(
    ctx: UpdateContext, draft: Draft, subscription: Subscription
) -> TariffGroup | None:
    """The subscription's tariff while it sells extra devices to it (spec 3.3, 8.3)."""
    if subscription.device_limit <= 0 or subscription.status != "active":
        return None
    if "extra_devices" not in await ctx.backends.catalog.capabilities(ctx.scope):
        return None
    tariffs = await _tariffs(ctx, draft)
    return tariffs[0] if tariffs and _sells_devices(tariffs[0].devices) else None


async def _quote(ctx: UpdateContext, draft: Draft) -> Quote:
    """The port's quote of the order; without a method it is a preview (precheck)."""
    method = draft.method if draft.method in _METHODS else None
    common: dict[str, Any] = {
        "use_bonus": draft.bonus,
        "method": method,
        "merchant_method": draft.merchant if method == "merchant" else None,
    }
    if draft.purpose in ("new", "renew"):
        if draft.option is None:
            raise NotFound()
        request = QuoteRequest(
            purpose=draft.purpose,  # type: ignore[arg-type]
            option_id=draft.option,
            tariff_id=draft.tariff,
            subscription_id=draft.sid,
            extra_devices=draft.extra,
            **common,
        )
    elif draft.purpose == "change":
        request = QuoteRequest(
            purpose="change", tariff_id=draft.tariff, subscription_id=draft.sid, **common
        )
    else:
        request = QuoteRequest(
            purpose="extra_devices",
            subscription_id=draft.sid,
            extra_devices=max(draft.extra or 1, 1),
            **common,
        )
    return await ctx.backends.catalog.quote(ctx.scope, _customer_id(ctx), request)
