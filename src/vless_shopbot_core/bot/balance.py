"""The main balance of the customer bot (row 3.10, spec 4.13, 8.3 «баланс»).

- «Баланс» in the main menu while `balance.enabled` is on, or off with money left on the
  customer's balance («раздел остаётся, пока у пользователя есть остаток»). The section shows
  the balance and «История операций»; «Пополнить» only while the balance is on.
- «История операций»: the balance and bonus rows of `Balance.history`, 10 a page, newest first;
  «Далее» follows the port's cursor, «Предыдущие» goes back over the cursors seen.
"""

from __future__ import annotations

from typing import Any

from aiogram import Router
from aiogram.types import CallbackQuery

from ..errors import NotFound
from ..models import Button, LedgerEntry
from ..texts import html_escape
from . import Action, OnAction, ScreenDeps, UpdateContext
from .info import rub
from .menu import BALANCE, MenuEntry, MenuFacts
from .ui import card, label, moment, nav_row

__all__ = ["HISTORY", "SECTION", "register"]

SECTION = "balance"
"""Menu action of «Баланс»."""
HISTORY = "balance_history"
"""«История операций»; data `c` is the page's cursor, `s` the cursors of the pages before."""

_MAX_PAGES = 50
"""Pages «Предыдущие» remembers; older ones start again from the first page."""


def register(router: Router, deps: ScreenDeps) -> None:
    deps.menu.add(MenuEntry("balance", BALANCE, _menu_entry))
    screens = Router(name="balance")
    screens.callback_query.register(on_section, OnAction(SECTION))
    screens.callback_query.register(on_history, OnAction(HISTORY))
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
    if not enabled:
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
