"""Promo codes of the customer bot (plan row 3.6, spec 4.5 «Промокод по шагам»).

Only with the `promos` capability. «Промокод» (`promo`, `/promo`) waits for a code, as today:

- a percent or ruble code is checked and remembered by `Promos.activate` for the next payment;
  the screen shows it with «Открыть каталог». A new code replaces the waiting one and the bot
  names the replaced code (spec 4.5 step 4). While a code waits, «Промокод» shows it and still
  takes a new one;
- a free-days code is applied with `Promos.apply_days` after a confirmation: with several active
  subscriptions the bot first asks which one to extend, without any it names the new
  subscription on the code's tariff (spec 4.4, 4.5 step 3);
- a refusal of the port (unknown, used or expired code, wrong audience, sales closed) is the
  error screen with the port's text, and the bot keeps waiting for a code, as today.

The menu entry «Промокод» is added to `ScreenDeps.menu` in `register`.
"""

from __future__ import annotations

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from ..errors import NotFound, TermsRequired
from ..models import Button, Promo, Subscription
from ..ports import Promos
from . import Action, Expecting, OnAction, ScreenDeps, UpdateContext
from .info import capabilities, icon_label, promo_reward, section
from .menu import PROMO, MenuEntry, MenuFacts
from .start import pending_consent, show_consent
from .ui import card, label, nav_row

__all__ = ["CATALOG", "INPUT", "MAX_CODE", "register"]

CATALOG = "catalog"
"""Menu action of the catalog (row 3.4), with `intent="purchase"`."""
INPUT = "promo_code"
"""Name of the awaited text input."""
MAX_CODE = 40
"""Longest code the bot accepts, as today."""


def _menu_entry(ctx: UpdateContext, facts: MenuFacts) -> Button | None:
    """«Промокод» in the main menu, with the `promos` capability only."""
    if "promos" not in facts.capabilities or ctx.backends.promos is None:
        return None
    return ctx.button(label("promo", ctx.texts("button_promo")), "promo")


async def _promos(ctx: UpdateContext) -> tuple[Promos, str]:
    """The port and the customer id; a shop without promo codes is `NotFound`."""
    promos = ctx.backends.promos
    if promos is None or ctx.customer is None or "promos" not in await capabilities(ctx):
        raise NotFound()
    return promos, ctx.customer.id


def _card(ctx: UpdateContext, body: str, heading: str = "promo_heading") -> str:
    return card(heading, ctx.texts("promo_title"), body)


# Screens


async def promo_screen(ctx: UpdateContext) -> tuple[str, list[list[Button]]]:
    """The waiting code, or the request to send one (the bot then waits for it)."""
    promos, customer_id = await _promos(ctx)
    active = await promos.active(ctx.scope, customer_id)
    ctx.conversation.expect(INPUT)
    if active is not None:
        return pending_screen(ctx, active, hint=True)
    return _card(ctx, ctx.texts("promo_guide")), [nav_row(ctx)]


def pending_screen(
    ctx: UpdateContext, promo: Promo, *, replaced: str | None = None, hint: bool = False
) -> tuple[str, list[list[Button]]]:
    """A percent or ruble code that waits for the next payment.

    `replaced` is the code it took the place of; `hint` says how to replace it (the bot waits).
    """
    texts = ctx.texts
    lead = f"{texts('promo_replaced', code=replaced)}\n\n" if replaced else ""
    body = (
        f"{lead}{texts('promo_pending')}\n\n"
        f"{section('promo_code', texts('promo_code'), promo.code)}\n\n"
        f"{section('promo_reward', texts('promo_reward'), promo_reward(ctx, promo))}"
    )
    if hint:
        body += f"\n\n{texts('promo_replace_hint')}"
    catalog = ctx.button(
        icon_label("promo_continue", texts("button_open_catalog")), CATALOG, intent="purchase"
    )
    return _card(ctx, body), [[catalog], nav_row(ctx)]


async def days_screen(ctx: UpdateContext, promo: Promo) -> tuple[str, list[list[Button]]]:
    """A free-days code: which subscription to extend, or the confirmation right away."""
    targets = await _targets(ctx)
    if len(targets) <= 1:
        return confirm_screen(ctx, promo, targets[0] if targets else None)
    names = _names(targets)
    rows = [
        [
            ctx.button(
                icon_label("subscription", names[sub.id]),
                "promo_confirm",
                code=promo.code,
                sid=sub.id,
            )
        ]
        for sub in targets
    ]
    rows.append(nav_row(ctx, "promo"))
    return _card(ctx, ctx.texts("promo_choose_subscription")), rows


def confirm_screen(
    ctx: UpdateContext, promo: Promo, target: Subscription | None
) -> tuple[str, list[list[Button]]]:
    """The free days and the subscription they go to, with «Подтвердить»."""
    texts = ctx.texts
    name = _names([target])[target.id] if target else texts("promo_new_subscription")
    body = texts("promo_claim_confirm", reward=promo_reward(ctx, promo), subscription=name)
    confirm = ctx.button(
        icon_label("promo_claim", texts("button_confirm")),
        "promo_apply",
        style="success",
        code=promo.code,
        sid=target.id if target else None,
    )
    return _card(ctx, body), [[confirm], nav_row(ctx, "promo")]


def done_screen(
    ctx: UpdateContext, deps: ScreenDeps, subscription: Subscription
) -> tuple[str, list[list[Button]]]:
    """«Промокод использован» with a button to the subscription that got the days."""
    texts = ctx.texts
    rows: list[list[Button]] = []
    if "subscription" in deps.views:
        label_text = icon_label("subscription", texts("button_open_subscription"))
        rows.append([ctx.button(label_text, "promo_subscription", sid=subscription.id)])
    rows.append(nav_row(ctx))
    return _card(ctx, texts("promo_claimed"), "success_heading"), rows


async def _targets(ctx: UpdateContext) -> list[Subscription]:
    """Subscriptions free days may extend: the active ones, as today."""
    _, customer_id = await _promos(ctx)
    now = ctx.now()
    subs = await ctx.backends.subscriptions.list(ctx.scope, customer_id)
    return [sub for sub in subs if sub.status == "active" and sub.expires_at > now]


def _names(subs: list[Subscription]) -> dict[str, str]:
    """The tariff title of each subscription, with «#N» when titles repeat or are missing."""
    titles = [sub.tariff_title for sub in subs]
    return {
        sub.id: (
            sub.tariff_title
            if sub.tariff_title and titles.count(sub.tariff_title) == 1
            else f"{sub.tariff_title or ''} #{sub.seq}".strip()
        )
        for sub in subs
    }


async def _days_code(ctx: UpdateContext, action: Action) -> Promo:
    """The free-days code of a button, checked again: it may be used or gone by now."""
    promos, customer_id = await _promos(ctx)
    promo = await promos.activate(ctx.scope, customer_id, str(action.data.get("code") or ""))
    if promo.reward_type != "free_days":
        raise NotFound()
    return promo


# Handlers


def register(router: Router, deps: ScreenDeps) -> None:
    """«Промокод», the awaited code, the free-days confirmation and the menu entry."""
    deps.menu.add(MenuEntry("promo", PROMO, _menu_entry))
    screens = Router(name="promo")

    @screens.message(Command("promo"))
    async def promo_command(message: Message, ctx: UpdateContext) -> None:
        await ctx.send(*await promo_screen(ctx))

    @screens.callback_query(OnAction("promo"))
    async def promo_button(query: CallbackQuery, ctx: UpdateContext) -> None:
        await ctx.show(*await promo_screen(ctx))

    @screens.message(Expecting(INPUT), F.text, ~F.text.startswith("/"))
    async def code_sent(message: Message, ctx: UpdateContext) -> None:
        promos, customer_id = await _promos(ctx)
        code = (message.text or "").strip()
        if not code or len(code) > MAX_CODE or any(char.isspace() for char in code):
            await ctx.send(_card(ctx, ctx.texts("promo_invalid")), [nav_row(ctx)])
            return
        before = await promos.active(ctx.scope, customer_id)
        # A refusal escapes as the error screen and leaves the input awaited for another code.
        promo = await promos.activate(ctx.scope, customer_id, code)
        ctx.conversation.finish()
        if promo.reward_type == "free_days":
            await ctx.send(*await days_screen(ctx, promo))
            return
        replaced = before.code if before is not None and before.code != promo.code else None
        await ctx.send(*pending_screen(ctx, promo, replaced=replaced))

    @screens.callback_query(OnAction("promo_confirm"))
    async def confirm(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        promo = await _days_code(ctx, action)
        target = await _subscription(ctx, action)
        await ctx.show(*confirm_screen(ctx, promo, target))

    @screens.callback_query(OnAction("promo_apply"))
    async def apply(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        promos, customer_id = await _promos(ctx)
        # Without consent to the current documents the consent screen comes first, as for the
        # trial (row 3.2); after «Принимаю условия» the customer confirms the code again.
        legal = await pending_consent(ctx)
        if legal is not None:
            await show_consent(ctx, legal)
            return
        sid = action.data.get("sid")
        try:
            subscription = await promos.apply_days(
                ctx.scope,
                customer_id,
                str(action.data.get("code") or ""),
                None if sid is None else str(sid),
                ctx.request_key(),
            )
        except TermsRequired:
            legal = await ctx.backends.legal.current(ctx.scope)
            if legal is None:
                raise
            await show_consent(ctx, legal)
            return
        await ctx.show(*done_screen(ctx, deps, subscription))

    @screens.callback_query(OnAction("promo_subscription"))
    async def open_subscription(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        subscription = await _subscription(ctx, action)
        view = deps.views.get("subscription")
        if subscription is None or view is None:
            raise NotFound()
        await view(ctx, subscription)

    router.include_router(screens)


async def _subscription(ctx: UpdateContext, action: Action) -> Subscription | None:
    """The customer's subscription named by `sid` of the button; another one's is `NotFound`."""
    sid = action.data.get("sid")
    if sid is None:
        return None
    customer_id = ctx.customer.id if ctx.customer is not None else ""
    subscription = await ctx.backends.subscriptions.get(ctx.scope, customer_id, str(sid))
    if subscription is None:
        raise NotFound()
    return subscription
