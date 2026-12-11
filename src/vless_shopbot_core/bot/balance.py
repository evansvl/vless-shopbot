"""The main balance of the customer bot (row 3.10, spec 4.13, 8.3 «баланс»).

- «Баланс» in the main menu while `balance.enabled` is on, or off with money left on the
  customer's balance («раздел остаётся, пока у пользователя есть остаток»). The section shows
  the balance and «История операций»; «Пополнить» only while the balance is on.
- «История операций»: the balance and bonus rows of `Balance.history`, 10 a page, newest first;
  «Далее» follows the port's cursor, «Предыдущие» goes back over the cursors seen.
- «Пополнить»: the bot waits for the amount in rubles, then offers the methods that take it
  (a merchant method from its minimum, «Звёзды Telegram» from one star) and opens the topup
  with `Balance.topup` under the key of the pressed button, so a second tap or a repeated
  update gives the same topup. It is then shown and paid as any order of row 3.5
  (`payments.present`): the link and «Проверить оплату», or the stars invoice, once.
- The two buttons of the quote (`purchase.PAY_BALANCE`, `purchase.TOPUP_PAY`): «С баланса»
  pays with `Balance.pay` under the key of the button, so a double tap or a repeated update
  pays once; when the port finds too little money (`InsufficientFunds`) nothing is charged and
  the step of methods shows how to top up. «Пополнить на N ₽ и оплатить» opens a topup with
  `then_pay_quote_id`; the port pays the order once that topup is paid (spec 4.13).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from ..errors import InsufficientFunds, InvalidInput, NotFound
from ..models import Button, LedgerEntry, TopupRequest
from ..money.balance import merchant_topup_minimum_kop, stars_for_kop, stars_topup_max_kop
from ..money.stars import MAX_INVOICE_STARS
from ..texts import html_escape
from . import Action, Expecting, OnAction, ScreenDeps, UpdateContext
from .info import rub, section
from .menu import BALANCE, MenuEntry, MenuFacts
from .payments import present, show_order
from .purchase import PAY_BALANCE, PAY_METHOD, TOPUP_PAY, Draft, forward, refuse_held_target
from .start import pending_consent, show_consent
from .ui import card, label, moment, nav_row

__all__ = [
    "AMOUNT",
    "HISTORY",
    "SECTION",
    "TOPUP",
    "TOPUP_CREATE",
    "parse_kopecks",
    "parse_rubles",
    "register",
]

SECTION = "balance"
"""Menu action of «Баланс»."""
HISTORY = "balance_history"
"""«История операций»; data `c` is the page's cursor, `s` the cursors of the pages before."""

TOPUP = "topup"
"""«Пополнить»: the request for the amount."""
TOPUP_CREATE = "topup_create"
"""A method of the topup: data `a` (kopecks), `m`, `mm` (merchant method) and `key`."""
AMOUNT = "topup_amount"
"""Name of the awaited amount."""

_MAX_PAGES = 50
"""Pages «Предыдущие» remembers; older ones start again from the first page."""
MAX_TOPUP_KOP = 100_000_000
"""The largest topup the bot takes from one message: 1 000 000 ₽."""
_RUBLES = re.compile(r"([0-9]{1,1000})(?:[.,]([0-9]{1,2}))?")


def register(router: Router, deps: ScreenDeps) -> None:
    deps.menu.add(MenuEntry("balance", BALANCE, _menu_entry))
    screens = Router(name="balance")
    screens.callback_query.register(on_section, OnAction(SECTION))
    screens.callback_query.register(on_history, OnAction(HISTORY))
    screens.callback_query.register(on_topup, OnAction(TOPUP))
    screens.callback_query.register(on_create, OnAction(TOPUP_CREATE))
    screens.callback_query.register(on_pay_balance, OnAction(PAY_BALANCE))
    screens.callback_query.register(on_topup_pay, OnAction(TOPUP_PAY))
    screens.message.register(on_amount, Expecting(AMOUNT), F.text, ~F.text.startswith("/"))
    router.include_router(screens)


def _menu_entry(ctx: UpdateContext, facts: MenuFacts) -> Button | None:
    if not ctx.settings.balance.enabled and facts.balance_kop <= 0:
        return None
    return ctx.button(label("balance", ctx.texts("button_balance")), SECTION)


def _customer_id(ctx: UpdateContext) -> str:
    if ctx.customer is None:
        raise NotFound()
    return ctx.customer.id


# Section


async def on_section(query: CallbackQuery, ctx: UpdateContext) -> None:
    await show_section(ctx)


async def show_section(ctx: UpdateContext) -> None:
    """The balance, what it pays for and its buttons; with the balance off only what is left."""
    texts = ctx.texts
    account = await ctx.backends.balance.account(ctx.scope, _customer_id(ctx))
    enabled = ctx.settings.balance.enabled
    if not enabled and account.balance_kop <= 0:
        raise NotFound()
    parts = [texts("balance_amount", amount=rub(account.balance_kop)), texts("balance_guide")]
    rows: list[list[Button]] = []
    if enabled:
        rows.append([ctx.button(label("topup", texts("button_topup")), TOPUP)])
    else:
        parts.append(texts("topup_disabled"))
    rows.append([ctx.button(label("history", texts("button_balance_history")), HISTORY)])
    rows.append(nav_row(ctx))
    await ctx.show(card("balance_heading", texts("balance_title"), "\n\n".join(parts)), rows)


# History


async def on_history(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    cursor, seen = _page(action.data)
    page = await ctx.backends.balance.history(ctx.scope, _customer_id(ctx), cursor)
    texts = ctx.texts
    body = "\n\n".join(_entry(ctx, entry) for entry in page.entries)
    rows: list[list[Button]] = []
    steps: list[Button] = []
    if seen:
        back: dict[str, Any] = {"s": seen[:-1]} if len(seen) > 1 else {}
        if seen[-1]:
            back["c"] = seen[-1]
        steps.append(ctx.button(label("downgrade", texts("button_prev")), HISTORY, **back))
    if page.next_cursor is not None:
        forward = {"c": page.next_cursor, "s": [*seen, cursor or ""][-_MAX_PAGES:]}
        steps.append(ctx.button(label("upgrade", texts("button_next")), HISTORY, **forward))
    if steps:
        rows.append(steps)
    rows.append(nav_row(ctx, SECTION))
    text = card(
        "history_heading",
        texts("balance_history_title"),
        body or texts("balance_history_empty"),
    )
    await ctx.show(text, rows)


def _page(data: Any) -> tuple[str | None, list[str]]:
    """The cursor of the page and the cursors of the pages before ("" is the first page)."""
    cursor, seen = data.get("c"), data.get("s", [])
    if cursor is not None and not isinstance(cursor, str):
        raise NotFound()
    if not isinstance(seen, list) or not all(isinstance(item, str) for item in seen):
        raise NotFound()
    return cursor or None, seen


def _entry(ctx: UpdateContext, entry: LedgerEntry) -> str:
    """«04.12.2026 15:00 МСК» and «Пополнение: +500,00 ₽» under it."""
    texts = ctx.texts
    key = f"ledger_{entry.kind}"
    kind = html_escape(texts(key) if key in _KINDS else texts("ledger_other"))
    sign = "+" if entry.amount_kop > 0 else ""
    return f"{moment(ctx, entry.created_at)}\n{kind}: {sign}{rub(entry.amount_kop)}"


_KINDS = frozenset(
    f"ledger_{kind}"
    for kind in (
        "topup",
        "charge",
        "refund",
        "adjustment",
        "reversal",
        "dispute_won",
        "referral",
        "referral_reversal",
        "referral_restore",
        "spend",
        "spend_release",
        "spend_late",
    )
)


# Topup


@dataclass(frozen=True)
class _Method:
    method: str  # "merchant" or "stars"
    merchant: str | None
    title: str
    minimum_kop: int


async def _methods(ctx: UpdateContext) -> list[_Method]:
    """The methods a topup can be paid with now, with their smallest amount (spec 4.13)."""
    status = await ctx.backends.storefront.status(ctx.scope)
    payments = ctx.settings.payments
    found: list[_Method] = []
    if status.merchant_ok:
        for method in await ctx.backends.merchant.methods(ctx.scope):
            minimum = merchant_topup_minimum_kop(payments.min_payment_kop, method.min_kop)
            found.append(_Method("merchant", method.id, method.title, minimum))
    if payments.stars_enabled and payments.stars_rate is not None and status.stars_ok:
        found.append(_Method("stars", None, label("stars", ctx.texts("pay_stars")), 1))
    return found


def _takes(ctx: UpdateContext, method: _Method, amount_kop: int) -> bool:
    """The method's minimum, and for stars at most one Telegram invoice of stars."""
    if amount_kop < method.minimum_kop:
        return False
    rate = ctx.settings.payments.stars_rate
    if method.method == "stars" and rate is not None:
        return stars_for_kop(amount_kop, rate) <= MAX_INVOICE_STARS
    return True


async def on_topup(query: CallbackQuery, ctx: UpdateContext) -> None:
    """«Пополнить»: the amount, with the smallest one a method takes."""
    if not ctx.settings.balance.enabled:
        await show_section(ctx)
        return
    await ctx.show(*await _prompt(ctx))


def _stars_max_kop(ctx: UpdateContext, methods: list[_Method]) -> int | None:
    """The largest stars topup when stars are offered and it is below what the bot takes."""
    rate = ctx.settings.payments.stars_rate
    if rate is None or not any(method.method == "stars" for method in methods):
        return None
    largest = stars_topup_max_kop(rate)
    return largest if largest < MAX_TOPUP_KOP else None


async def _prompt(
    ctx: UpdateContext, amount_kop: int | None = None
) -> tuple[str, list[list[Button]]]:
    """The request of the sum; `amount_kop` is a sum just refused, said why when it is above
    the stars maximum."""
    texts = ctx.texts
    methods = await _methods(ctx)
    rows = [nav_row(ctx, SECTION)]
    if not methods:
        ctx.conversation.finish()
        return card("balance_heading", texts("balance_title"), texts("payment_methods_none")), rows
    links = [method.minimum_kop for method in methods if method.method == "merchant"]
    smallest = rub(min(links)) if links else "1 ⭐"
    parts = [texts("topup_prompt", min=smallest)]
    largest = _stars_max_kop(ctx, methods)
    if largest is not None:
        if amount_kop is not None and amount_kop > largest:
            parts.insert(0, texts("topup_stars_over"))
        parts.append(texts("topup_stars_max", amount=rub(largest)))
    ctx.conversation.expect(AMOUNT)
    return card("balance_heading", texts("balance_title"), "\n\n".join(parts)), rows


def parse_kopecks(text: str) -> int | None:
    """Kopecks of «500», «500,50» or «1 000 ₽»; None when it is not a positive amount.

    No upper limit: a withdrawal compares the amount with the balance (row 3.11)."""
    cleaned = re.sub(r"[\s\u00a0]", "", text).removesuffix("₽").removesuffix("руб.")
    cleaned = cleaned.removesuffix("руб").removesuffix("р.").removesuffix("р")
    found = _RUBLES.fullmatch(cleaned)
    if found is None:
        return None
    kopecks = int(found.group(1)) * 100 + int((found.group(2) or "0").ljust(2, "0"))
    return kopecks if kopecks > 0 else None


def parse_rubles(text: str) -> int | None:
    """A top-up amount: `parse_kopecks` up to `MAX_TOPUP_KOP`, else None."""
    kopecks = parse_kopecks(text)
    return kopecks if kopecks is not None and kopecks <= MAX_TOPUP_KOP else None


async def on_amount(message: Message, ctx: UpdateContext) -> None:
    """The amount: the methods that take it, or the request again."""
    amount = parse_rubles(message.text or "")
    methods = [m for m in await _methods(ctx) if amount is not None and _takes(ctx, m, amount)]
    if amount is None or not methods or not ctx.settings.balance.enabled:
        await ctx.send(*await _prompt(ctx, amount))
        return
    ctx.conversation.finish()
    texts = ctx.texts
    rows = [
        [
            ctx.button(
                method.title,
                TOPUP_CREATE,
                a=amount,
                m=method.method,
                mm=method.merchant,
                key=ctx.request_key(f"topup_{index}"),
            )
        ]
        for index, method in enumerate(methods)
    ]
    rows.append(nav_row(ctx, TOPUP))
    body = (
        f"{section('quote_total', texts('quote_total'), rub(amount))}\n\n"
        f"{texts('payment_method_body')}"
    )
    await ctx.send(card("payment_method_heading", texts("payment_method_title"), body), rows)


async def on_create(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    """A method of the topup: the topup of this button, then its order (spec 4.13, 4.5)."""
    data = action.data
    amount, method, merchant, key = data.get("a"), data.get("m"), data.get("mm"), data.get("key")
    if (
        type(amount) is not int
        or method not in ("merchant", "stars")
        or not isinstance(key, str)
        or (merchant is not None and not isinstance(merchant, str))
    ):
        raise InvalidInput()
    legal = await pending_consent(ctx)
    if legal is not None:
        # Spec 8.6: the stars invoice is checked against the accepted documents.
        await show_consent(ctx, legal)
        return
    request = TopupRequest(
        request_key=key,
        amount_kop=amount,
        method=method,
        merchant_method=merchant if method == "merchant" else None,
    )
    payment = await ctx.backends.balance.topup(ctx.scope, _customer_id(ctx), request)
    await present(ctx, query, payment)


# Paying an order (the quote of `purchase`)


async def on_pay_balance(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    """«С баланса»: the quote paid from the balance once, then the paid order (spec 4.13)."""
    data = action.data
    draft = Draft.of(data)
    quote_id, key = data.get("q"), data.get("key")
    if not isinstance(quote_id, str) or not isinstance(key, str):
        raise InvalidInput()
    await refuse_held_target(ctx, data)
    try:
        settled = await ctx.backends.balance.pay(ctx.scope, _customer_id(ctx), quote_id, key)
    except InsufficientFunds:
        # Nothing was charged: the step of methods offers to top up the shortfall.
        await forward(ctx, Draft.of({**draft.data(), "m": None, "mm": None}), PAY_METHOD)
        return
    payment = await ctx.backends.payments.for_payer(ctx.scope, settled.payment_id, ctx.user.id)
    if payment is None:
        raise NotFound()
    legal = await ctx.backends.legal.current(ctx.scope)
    await show_order(ctx, payment, legal, settlement=settled)


async def on_topup_pay(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    """«Пополнить на N ₽ и оплатить»: the topup with the order's quote, then its order."""
    data = action.data
    quote_id, amount, method = data.get("q"), data.get("n"), data.get("tm")
    merchant, key = data.get("mm"), data.get("key")
    if (
        not isinstance(quote_id, str)
        or type(amount) is not int
        or method not in ("merchant", "stars")
        or not isinstance(key, str)
        or (merchant is not None and not isinstance(merchant, str))
    ):
        raise InvalidInput()
    legal = await pending_consent(ctx)
    if legal is not None:
        await show_consent(ctx, legal)
        return
    request = TopupRequest(
        request_key=key,
        amount_kop=amount,
        method=method,
        merchant_method=merchant if method == "merchant" else None,
        then_pay_quote_id=quote_id,
    )
    payment = await ctx.backends.balance.topup(ctx.scope, _customer_id(ctx), request)
    await present(ctx, query, payment)
