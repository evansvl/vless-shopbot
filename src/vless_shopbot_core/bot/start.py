"""Start, consent to the documents, channel subscription, ban and the main menu (row 3.2).

Spec 8.3 and 8.6, behaviour of the old bot (`adapter`: `main`, `legal_gate`, its channel gate
`port/membership.py`, both removed in row 3.8, and `shop_bot.bot.middlewares`):

- `/start` (with any payload: `ref_<code>` is taken by the middleware) clears the dialog and
  shows the main menu; «Главное меню» (`main`) and the stable `a:main` of old notices too.
- Consent: while the customer has not accepted the current terms and policy (`consent.
  needs_consent`), the main menu is replaced by the welcome screen with both documents and
  «Принимаю условия». A shop without published documents (standalone that has none, plan 10.13)
  shows the menu without that step.
- Channel: with `channel.required` every message and button of the shop screens first checks
  membership by `getChatMember`; a customer outside the channel gets the channel screen.
  Stars payment messages always pass.
- Ban: `banned` view, which `ShopApp` uses for a banned customer.
- A button or message no screen takes opens the main menu, as the current bot did.

The main menu draws the entries of `ScreenDeps.menu` (`bot.menu`): this module adds the
sections of the current bot, other modules add theirs.

Row 3.7: the option `start.staff` (`ScreenDeps.options`), an async `(ctx) -> bool`, tells
whether the user is staff of the shop (standalone: an ID of `install.telegram.admin_ids`).
Staff pass the channel gate, and the menu facts carry it (`MenuFacts.staff`) for an admin
entry. Without the option nobody is staff.

Row 3.12 (spec 8.3, 8.6): «📄 Документы» is always in the menu and opens the terms, the policy
and «Возвраты» (the `refund` section of the terms); with `menu.show_expiry` (on by default) the
menu text names the nearest end of an active subscription and how many more there are.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Message, TelegramObject

from ..consent import needs_consent
from ..conversations import Action, OnAction, OnStable
from ..errors import TermsRequired
from ..middleware import ESCAPING, UpdateContext
from ..models import Button, LegalSet, Subscription
from ..settings.validators import tme_channel
from . import ScreenDeps
from .menu import (
    BONUSES,
    CATALOG,
    DOCUMENTS,
    HELP,
    PROFILE,
    PROMO,
    SUBSCRIPTIONS,
    TRIAL,
    MenuEntry,
    MenuFacts,
)
from .ui import card, days_left, label, moment, nav_row

__all__ = [
    "ACCEPT",
    "STAFF_OPTION",
    "CHANNEL_CHECK",
    "DOCUMENTS_ACTION",
    "MAIN",
    "Membership",
    "membership",
    "pending_consent",
    "register",
]

log = logging.getLogger(__name__)

MAIN = "main"
"""Menu action and stable action of the main menu."""
ACCEPT = "accept_terms"
"""«Принимаю условия»; its data are the ids of the accepted editions."""
CHANNEL_CHECK = "channel_check"
"""«Я подписался» on the channel screen."""
DOCUMENTS_ACTION = "documents"
"""«Документы» of the main menu (row 3.12)."""

STAFF_OPTION = "start.staff"
"""`ScreenDeps.options` key of the async `(ctx) -> bool` that says whether the user is staff."""

Staff = Callable[[UpdateContext], Awaitable[bool]]

Membership = Literal["member", "outside", "unknown", "unconfigured"]
_MEMBER = frozenset({"creator", "administrator", "member"})


def register(router: Router, deps: ScreenDeps) -> None:
    """Start, consent, channel gate, ban, main menu and its built-in entries."""
    screens = _Start(deps)
    for entry in _ENTRIES:
        deps.menu.add(entry, default=True)
    deps.views[MAIN] = screens.show_main
    deps.views["banned"] = show_banned

    gate = _ChannelGate(deps.options.get(STAFF_OPTION))
    router.message.middleware(gate)
    router.callback_query.middleware(gate)

    start = Router(name="start")
    start.message.register(screens.on_start, CommandStart())
    start.callback_query.register(screens.on_main, OnAction(MAIN))
    start.callback_query.register(screens.on_main, OnStable(MAIN))
    start.callback_query.register(screens.on_accept, OnAction(ACCEPT))
    start.callback_query.register(screens.on_trial, OnAction("trial"))
    start.callback_query.register(screens.on_channel_check, OnAction(CHANNEL_CHECK, answers=True))
    start.callback_query.register(show_documents, OnAction(DOCUMENTS_ACTION))
    router.include_router(start)

    # Tried after every screen module: an expired or unknown button, any other message.
    deps.last.callback_query.register(screens.on_unknown_button)
    deps.last.message.register(
        screens.on_other_message, F.successful_payment.is_(None), F.refunded_payment.is_(None)
    )


class _Start:
    def __init__(self, deps: ScreenDeps):
        self.deps = deps

    # Handlers

    async def on_start(self, message: Message, ctx: UpdateContext) -> None:
        ctx.conversation.clear()
        await self.show_main(ctx)

    async def on_main(self, query: CallbackQuery, ctx: UpdateContext) -> None:
        await self.show_main(ctx)

    async def on_unknown_button(self, query: CallbackQuery, ctx: UpdateContext) -> None:
        await ctx.answer()
        await self.show_main(ctx)

    async def on_other_message(self, message: Message, ctx: UpdateContext) -> None:
        await self.show_main(ctx)

    async def on_accept(self, query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        if ctx.customer is None:
            return
        legal = await ctx.backends.legal.current(ctx.scope)
        if legal is None:
            await self.show_main(ctx)
            return
        shown = (action.data.get("terms"), action.data.get("policy"))
        if shown != (legal.terms.id, legal.policy.id):
            # The documents changed after the screen was shown: show the current ones.
            await show_consent(ctx, legal)
            return
        ctx.customer = await ctx.backends.customers.accept_terms(ctx.scope, ctx.customer.id, legal)
        await self.show_main(ctx)

    async def on_trial(self, query: CallbackQuery, ctx: UpdateContext) -> None:
        if ctx.customer is None:
            return
        legal = await pending_consent(ctx)
        if legal is not None:
            await show_consent(ctx, legal)
            return
        try:
            subscription = await ctx.backends.subscriptions.start_trial(
                ctx.scope, ctx.customer.id, ctx.request_key()
            )
        except TermsRequired:
            legal = await ctx.backends.legal.current(ctx.scope)
            if legal is None:
                raise
            await show_consent(ctx, legal)
            return
        view = self.deps.views.get("subscription")
        if view is not None:
            await view(ctx, subscription)
        else:
            await self.show_main(ctx)

    async def on_channel_check(self, query: CallbackQuery, ctx: UpdateContext) -> None:
        status = await membership(ctx) if ctx.settings.channel.required else "member"
        if status == "member":
            await ctx.answer()
            await self.show_main(ctx)
        elif status == "outside":
            await ctx.answer(ctx.texts("channel_not_joined"), alert=True)
        else:
            await ctx.answer()
            await show_channel(ctx, status)

    # Main menu

    async def show_main(self, ctx: UpdateContext) -> None:
        """The main menu, or the consent screen while the documents are not accepted."""
        if ctx.customer is None:
            return
        ctx.conversation.finish()
        legal = await pending_consent(ctx)
        if legal is not None:
            await show_consent(ctx, legal)
            return
        facts = await _facts(ctx, self.deps.options.get(STAFF_OPTION))
        body = ctx.texts("welcome")
        if ctx.settings.menu.show_expiry and (expiry := _expiry(ctx, facts.subscriptions)):
            body += "\n\n" + expiry
        text = card("menu_heading", ctx.texts("menu_title"), body)
        await ctx.show(text, self.deps.menu.rows(ctx, facts))


def _expiry(ctx: UpdateContext, subscriptions: tuple[Subscription, ...]) -> str | None:
    """«Подписка действует до …», or the nearest end and «ещё N» with several (spec 8.3).

    A held subscription (row 3.8: any retention but "none") is not active here; when only held
    ones are left, the menu names their state, «На проверке» before «Архив».
    """
    now = ctx.now()
    held = [s for s in subscriptions if s.retention != "none"]
    active = sorted(
        (
            s
            for s in subscriptions
            if s.status == "active" and s.expires_at > now and s.retention == "none"
        ),
        key=lambda s: s.expires_at,
    )
    if not active:
        if not held:
            return None
        archived = all(s.retention == "archived" for s in held)
        state = "subscription_state_archived" if archived else "subscription_state_review"
        return ctx.texts("menu_held", status=ctx.texts(state))
    nearest = active[0].expires_at
    params = {"expires_at": moment(ctx, nearest), "days_left": days_left(now, nearest)}
    if len(active) == 1:
        return ctx.texts("menu_expiry", **params)
    return ctx.texts("menu_expiry_more", n=len(active) - 1, **params)


async def _facts(ctx: UpdateContext, staff: Staff | None = None) -> MenuFacts:
    backends, scope = ctx.backends, ctx.scope
    customer_id = ctx.customer.id if ctx.customer else ""
    capabilities = await backends.catalog.capabilities(scope)
    subscriptions = tuple(await backends.subscriptions.list(scope, customer_id))
    trial = (
        await backends.catalog.trial(scope, customer_id) if ctx.settings.trial.days > 0 else None
    )
    account = await backends.balance.account(scope, customer_id)
    return MenuFacts(
        capabilities=capabilities,
        subscriptions=subscriptions,
        trial=trial,
        balance_kop=account.balance_kop,
        staff=staff is not None and await staff(ctx),
    )


# Built-in entries of the main menu: the sections of the current bot (snapshot main_menu).


Visible = Callable[[UpdateContext, MenuFacts], bool]


def _entry(
    key: str, order: int, text_key: str, *, style: Any = None, when: Visible | None = None
) -> MenuEntry:
    """A button with the action `key`; `when` hides it for this customer."""

    def button(ctx: UpdateContext, facts: MenuFacts) -> Button | None:
        if when is not None and not when(ctx, facts):
            return None
        return ctx.button(label(key, ctx.texts(text_key)), key, style=style)

    return MenuEntry(key, order, button)


def _subscriptions(ctx: UpdateContext, facts: MenuFacts) -> Button:
    text = ctx.texts("button_subscriptions", n=len(facts.subscriptions))
    return ctx.button(label("subscriptions", text), "subscriptions")


_ENTRIES = (
    _entry("catalog", CATALOG, "button_catalog", style="primary"),
    _entry("trial", TRIAL, "button_trial", style="primary", when=lambda c, f: f.trial is not None),
    MenuEntry("subscriptions", SUBSCRIPTIONS, _subscriptions),
    _entry("profile", PROFILE, "button_profile"),
    _entry(
        "bonuses",
        BONUSES,
        "button_bonuses",
        when=lambda c, f: bool({"bonuses", "referrals"} & f.capabilities),
    ),
    _entry(
        "promo",
        PROMO,
        "button_promo",
        when=lambda c, f: "promos" in f.capabilities and c.backends.promos is not None,
    ),
    _entry("help", HELP, "button_faq"),
    _entry(DOCUMENTS_ACTION, DOCUMENTS, "button_documents"),
)


# Documents (row 3.12)


async def show_documents(query: CallbackQuery, ctx: UpdateContext) -> None:
    """«Документы»: the terms, the policy and «Возвраты» of the bot (spec 8.6)."""
    legal = await ctx.backends.legal.current(ctx.scope)
    rows: list[list[Button]] = []
    if legal is None:
        body = ctx.texts("documents_unavailable")
    else:
        body = ctx.texts("documents_body")
        rows = [
            [ctx.link_button(label("terms", ctx.texts("button_terms")), legal.terms.url)],
            [ctx.link_button(label("policy", ctx.texts("button_policy")), legal.policy.url)],
            [ctx.link_button(label("refund", ctx.texts("button_refund")), legal.refund_url)],
        ]
    rows.append(nav_row(ctx))
    await ctx.show(card("documents_heading", ctx.texts("documents_title"), body), rows)


# Consent


async def pending_consent(ctx: UpdateContext) -> LegalSet | None:
    """The current documents if the customer must accept them now, otherwise None."""
    if ctx.customer is None:
        return None
    legal = await ctx.backends.legal.current(ctx.scope)
    if legal is None or not needs_consent(ctx.customer, legal):
        return None
    return legal


async def show_consent(ctx: UpdateContext, legal: LegalSet) -> None:
    """The welcome screen with both documents and «Принимаю условия» (spec 8.6)."""
    text = card("legal_heading", ctx.texts("legal_title"), ctx.texts("legal_body"))
    rows = [
        [ctx.link_button(label("policy", ctx.texts("button_policy")), legal.policy.url)],
        [ctx.link_button(label("terms", ctx.texts("button_terms")), legal.terms.url)],
        [
            ctx.button(
                label(ACCEPT, ctx.texts("button_accept_legal")),
                ACCEPT,
                style="success",
                terms=legal.terms.id,
                policy=legal.policy.id,
            )
        ],
    ]
    await ctx.show(text, rows)


# Ban


async def show_banned(ctx: UpdateContext) -> None:
    """What a banned customer gets instead of any screen (old `SafetyMiddleware`)."""
    await ctx.answer()
    if ctx.chat_id is not None:
        await ctx.send(ctx.texts("banned"))


# Channel


async def membership(ctx: UpdateContext) -> Membership:
    """Whether the customer is in the shop's channel (`getChatMember` by @name)."""
    url = ctx.settings.channel.url
    name = tme_channel(str(url)) if url else None
    if name is None or ctx.user is None:
        return "unconfigured"
    try:
        member = await ctx.bot.get_chat_member(chat_id=f"@{name}", user_id=ctx.user.id)
    except ESCAPING:
        raise
    except (TelegramAPIError, PermissionError) as error:
        # PermissionError: a session guard in front of the Bot API refused the check.
        log.warning(
            "operation=channel_check result=failed bot=%s error_type=%s",
            ctx.scope.bot_id,
            type(error).__name__,
        )
        return "unknown"
    if member.status in _MEMBER or (
        member.status == "restricted" and getattr(member, "is_member", False)
    ):
        return "member"
    return "outside"


async def show_channel(ctx: UpdateContext, status: Membership) -> None:
    """«Подписка на канал»: the link to the channel and «Я подписался»."""
    body = {
        "outside": "channel_required",
        "unknown": "channel_check_failed",
        "unconfigured": "channel_not_configured",
    }.get(status, "channel_required")
    rows: list[list[Button]] = []
    url = ctx.settings.channel.url
    if url and status != "unconfigured":
        rows.append([ctx.link_button(label("channel", ctx.texts("button_channel_open")), str(url))])
        rows.append(
            [
                ctx.button(
                    label(CHANNEL_CHECK, ctx.texts("button_channel_joined")),
                    CHANNEL_CHECK,
                    style="primary",
                )
            ]
        )
    await ctx.show(card("channel_heading", ctx.texts("channel_title"), ctx.texts(body)), rows)


class _ChannelGate(BaseMiddleware):
    """Inner middleware of the shop screens: the channel screen until the customer joins.

    Staff (`start.staff`) pass without the check, as admins did in the old bot.
    """

    def __init__(self, staff: Staff | None = None):
        self.staff = staff

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        ctx: UpdateContext | None = data.get("ctx")
        action: Action | None = data.get("action")
        if (
            ctx is None
            or ctx.customer is None
            or not ctx.settings.channel.required
            or _payment(event)
            or (action is not None and action.name == CHANNEL_CHECK and not action.stable)
        ):
            return await handler(event, data)
        if self.staff is not None and await self.staff(ctx):
            return await handler(event, data)
        status = await membership(ctx)
        if status == "member":
            return await handler(event, data)
        await ctx.answer()
        await show_channel(ctx, status)
        return None


def _payment(event: TelegramObject) -> bool:
    """A Stars payment that already happened: recorded whatever the channel says."""
    return isinstance(event, Message) and (
        event.successful_payment is not None or event.refunded_payment is not None
    )
