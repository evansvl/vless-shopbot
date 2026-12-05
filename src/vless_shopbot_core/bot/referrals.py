"""The referral section of the customer bot (row 3.11, spec 4.14, 8.3 «рефералка»).

- «Реферальная система» (`referral`) from «Бонусы», «Профиль» and the FAQ topic, with the
  screen to go back to in the data `origin`; the stable `a:referral` of a withdrawal notice opens
  it too. With one level the screen is the old bot's: reward, invited, earned and the invite
  link with «Скопировать ссылку»; with two or three each level has its own line.
- The withdrawal block: the referral balance, where rewards go now, why there is no
  withdrawal (below zero, below the smallest minimum, no methods left), the saved accounts and
  the request in work. It is shown while withdrawal is on, and with it off while money is left
  on the referral balance or a request is in work (spec 4.14 «Выключение вывода»).
- With the program switched off and money left, the section keeps only the withdrawal block
  (`info.LEFTOVERS_OPEN_SECTION`, owner question Q1 of row 3.11).
- «Привязать счёт» (`payout_methods`, then `payout_ask`): a method of `withdrawal.methods`, then
  the details in one message (spec 4.14 «Ввод реквизитов»). The conversation keeps only the
  method; the bot saves the details, then deletes the message with them. A refused message is
  deleted too (`DELETE_REFUSED`, owner question Q6); a temporary failure deletes nothing, the
  update is repeated. The details never reach logs, the conversation state, replies or keys.
"""

from __future__ import annotations

import re
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import CallbackQuery, Message

from ..errors import DomainError, InvalidInput, NotFound
from ..look import EXTRA_ICONS
from ..models import Button, PayoutMethod, ReferralInfo, WithdrawalRequest
from ..ports import Referrals
from ..texts import Html, html_escape
from . import Action, Expecting, OnAction, OnStable, ScreenDeps, UpdateContext, support
from .info import (
    LEFTOVERS_OPEN_SECTION,
    REFERRAL,
    capabilities,
    pending_withdrawal,
    percent_text,
    referrals_on,
    rub,
    section,
)
from .ui import card, label, nav_row

__all__ = [
    "DELETE_REFUSED",
    "DETAILS",
    "PAYOUT_ASK",
    "PAYOUT_METHODS",
    "SECTION",
    "SHOW_WELCOME",
    "register",
    "show_section",
]

SECTION = REFERRAL
"""Menu and stable action of «Реферальная система»."""
SHOW_WELCOME = True
"""Owner question Q4 of row 3.11: the welcome discount line on the referral screen."""
PAYOUT_METHODS = "payout_methods"
"""«Привязать счёт»: the methods; data `origin` as the section's."""
PAYOUT_ASK = "payout_ask"
"""A method of «Привязать счёт»: data `m` and `origin`."""
DETAILS = "payout_details"
"""Name of the awaited details; the conversation keeps only `m` and `origin`."""
DELETE_REFUSED = True
"""Owner question Q6 of row 3.11: refused details are deleted from the chat as well."""

# Where «Назад» leads, by the data `origin` of the entry button.
_BACK: dict[str, tuple[str, dict[str, Any]]] = {
    "bonuses": ("bonuses", {}),
    "profile": ("profile", {}),
    "faq": ("faq", {"topic": "referrals"}),
}
_USERNAME = re.compile(r"[A-Za-z0-9_]{5,32}")
_CODE = re.compile(r"[A-Za-z0-9_-]{1,60}")  # `/start` takes 64 characters with «ref_»


def register(router: Router, deps: ScreenDeps) -> None:
    screens = Router(name="referrals")
    screens.callback_query.register(on_section, OnAction(SECTION))
    screens.callback_query.register(on_section, OnStable(SECTION))
    screens.callback_query.register(on_payout_methods, OnAction(PAYOUT_METHODS))
    screens.callback_query.register(on_payout_ask, OnAction(PAYOUT_ASK))
    screens.message.register(on_details, Expecting(DETAILS), F.text, ~F.text.startswith("/"))
    router.include_router(screens)


def _customer_id(ctx: UpdateContext) -> str:
    if ctx.customer is None:
        raise NotFound()
    return ctx.customer.id


def _port(ctx: UpdateContext) -> Referrals:
    port = ctx.backends.referrals
    if port is None:
        raise NotFound()
    return port


async def on_section(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    await show_section(ctx, str(action.data.get("origin", "")))


async def show_section(ctx: UpdateContext, back: str = "", notice: str | None = None) -> None:
    """The section; `back` names the screen of «Назад» (the main menu when unknown), `notice`
    goes first in the body (a result such as «Реквизиты сохранены»)."""
    customer_id = _customer_id(ctx)
    caps = await capabilities(ctx)
    if "referrals" not in caps:
        raise NotFound()
    port = _port(ctx)
    found = await port.info(ctx.scope, customer_id)
    pending = await pending_withdrawal(ctx, port, customer_id)
    leftovers = found.referral_balance_kop != 0 or pending is not None
    on = referrals_on(ctx, caps)
    if not on and not (LEFTOVERS_OPEN_SECTION and leftovers):
        raise NotFound()
    texts = ctx.texts
    parts: list[str] = [notice] if notice else []
    rows: list[list[Button]] = []
    if on:
        parts.append(texts("referral_guide"))
        parts += _levels(ctx, found)
        if SHOW_WELCOME and found.welcome_percent > 0:
            parts.append(texts("referral_welcome", percent=percent_text(found.welcome_percent)))
    if found.payout == "withdrawal" or leftovers:
        parts += await _withdrawal_block(ctx, port, found, pending, rows)
        if ctx.settings.referrals.withdrawal.methods:
            payout = label("payout", texts("button_payout_details"))
            rows.append([ctx.button(payout, PAYOUT_METHODS, origin=back)])
    if on:
        link = await _link(ctx, found.ref_code)
        if link is None:
            parts.append(texts("referral_unavailable"))
        else:
            escaped = html_escape(link)
            title = f"{EXTRA_ICONS['referral_link']} {texts('referral_link')}"
            parts.append(f'{title}\n<a href="{escaped}">{escaped}</a>')
            rows.append([Button(texts("button_copy_link"), copy_text=link)])
    target, data = _BACK.get(back, ("main", {}))
    rows.append(nav_row(ctx, target, **data))
    await ctx.show(card("referral_heading", texts("referral_title"), "\n\n".join(parts)), rows)


def _levels(ctx: UpdateContext, found: ReferralInfo) -> list[str]:
    """One level as the old bot shows it; two or three with a line each and the total."""
    texts = ctx.texts
    levels = found.levels
    if not levels:
        return []
    if len(levels) == 1:
        level = levels[0]
        return [
            section("referral_reward", texts("referral_reward"), f"{percent_text(level.percent)}%"),
            section("referral_count", texts("referral_invited"), level.invited),
            section("profile_bonus", texts("referral_rewarded"), rub(level.earned_kop)),
        ]
    lines = [
        section(
            "referral_reward",
            texts("referral_level", n=level.level),
            Html(
                texts(
                    "referral_level_value",
                    percent=percent_text(level.percent),
                    invited=level.invited,
                    earned=rub(level.earned_kop),
                )
            ),
        )
        for level in levels
    ]
    total = sum(level.earned_kop for level in levels)
    return [
        texts("referral_levels_guide"),
        "\n".join(lines),
        section("profile_bonus", texts("referral_rewarded"), rub(total)),
    ]


def method_title(ctx: UpdateContext, method: str) -> str:
    return ctx.texts(f"payout_method_{method}")


async def _withdrawal_block(
    ctx: UpdateContext,
    port: Referrals,
    found: ReferralInfo,
    pending: WithdrawalRequest | None,
    rows: list[list[Button]],
) -> list[str]:
    """The referral balance and what can be done with it now (spec 4.14)."""
    texts = ctx.texts
    settings = ctx.settings.referrals.withdrawal
    balance = found.referral_balance_kop
    parts = [section("referral_balance", texts("referral_balance"), rub(balance))]
    on = found.payout == "withdrawal"
    parts.append(texts("referral_payout_withdrawal" if on else "referral_payout_switched"))
    methods = list(settings.methods)
    if pending is None and balance > 0 and not methods:
        # Owner question Q2 of row 3.11: no method to withdraw by, the customer asks support.
        parts.append(texts("withdraw_unavailable"))
        rows += support.contact_rows(ctx)
    elif pending is None and balance < 0:
        parts.append(texts("referral_balance_negative"))
    elif pending is None and methods:
        smallest = min(methods, key=settings.min_kop.for_method)
        minimum = settings.min_kop.for_method(smallest)
        if 0 < balance < minimum:
            title = method_title(ctx, smallest)
            parts.append(texts("withdraw_min", min=rub(minimum), method=title))
    hints = [
        h for h in await port.payout_details(ctx.scope, _customer_id(ctx)) if h.method in methods
    ]
    if hints:
        saved = "; ".join(
            texts("payout_method_with_hint", method=method_title(ctx, h.method), details=h.hint)
            for h in hints
        )
        parts.append(section("referral_accounts", texts("referral_accounts"), saved))
    if pending is not None:
        title = method_title(ctx, pending.method)
        amount = rub(pending.amount_kop)
        where = texts("withdraw_pending_to", method=title, details=pending.details_hint)
        parts.append(f"{texts('withdraw_pending', amount=amount, method=title)}\n{where}")
    return parts


async def _link(ctx: UpdateContext, code: str) -> str | None:
    """`https://t.me/<bot>?start=ref_<code>`, or None when the bot has no usable username."""
    try:
        me = await ctx.bot.me()
    except TelegramAPIError:
        return None
    username = me.username or ""
    if not _USERNAME.fullmatch(username) or not _CODE.fullmatch(code):
        return None
    return f"https://t.me/{username}?start=ref_{code}"


# «Привязать счёт»


def _method(ctx: UpdateContext, value: object) -> PayoutMethod | None:
    """The method of the data if the owner still offers it (spec 4.14)."""
    methods: list[str] = list(ctx.settings.referrals.withdrawal.methods)
    return value if isinstance(value, str) and value in methods else None  # type: ignore[return-value]


async def on_payout_methods(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    """The methods of the owner, a saved one with its hint."""
    back = str(action.data.get("origin", ""))
    customer_id = _customer_id(ctx)
    texts = ctx.texts
    methods = list(ctx.settings.referrals.withdrawal.methods)
    if not methods:
        await show_section(ctx, back)
        return
    hints = {h.method: h.hint for h in await _port(ctx).payout_details(ctx.scope, customer_id)}
    rows = [
        [
            ctx.button(
                _method_label(ctx, method, hints.get(method)), PAYOUT_ASK, m=method, origin=back
            )
        ]
        for method in methods
    ]
    rows.append(nav_row(ctx, SECTION, origin=back))
    await ctx.show(
        card("referral_heading", texts("referral_title"), texts("payout_choose_method")), rows
    )


def _method_label(ctx: UpdateContext, method: str, hint: str | None) -> str:
    """«Банковская карта», or «Банковская карта · •••• 1111» with saved details."""
    title = method_title(ctx, method)
    if hint is None:
        return title
    return ctx.texts("payout_method_with_hint", method=title, details=hint)


def _details_prompt(ctx: UpdateContext, method: str) -> str:
    return ctx.texts("payout_details_prompt", details=ctx.texts(f"payout_hint_{method}"))


async def on_payout_ask(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    """The request of the details of one method, in one message."""
    back = str(action.data.get("origin", ""))
    method = _method(ctx, action.data.get("m"))
    if method is None:
        await show_section(ctx, back, ctx.texts("withdraw_method_off"))
        return
    ctx.conversation.expect(DETAILS, m=method, origin=back)
    rows = [nav_row(ctx, PAYOUT_METHODS, origin=back)]
    body = _details_prompt(ctx, method)
    await ctx.show(card("referral_heading", ctx.texts("referral_title"), body), rows)


async def on_details(message: Message, ctx: UpdateContext) -> None:
    """Saves the details, then deletes the message with them (spec 4.14)."""
    draft = ctx.conversation.draft
    back = str(draft.get("origin", ""))
    method = _method(ctx, draft.get("m"))
    texts = ctx.texts
    if method is None:
        ctx.conversation.finish()
        await _delete(ctx, message)
        await show_section(ctx, back, texts("withdraw_method_off"))
        return
    try:
        hint = await _port(ctx).save_payout_details(
            ctx.scope, _customer_id(ctx), method, message.text or ""
        )
    except InvalidInput as error:
        kept = DELETE_REFUSED and not await _delete(ctx, message)
        if error.code == "withdrawal_method_disabled":
            ctx.conversation.finish()
            await show_section(ctx, back, _kept(ctx, texts("withdraw_method_off"), kept))
            return
        refused = texts("payout_details_invalid", details=texts(f"payout_hint_{method}"))
        rows = [nav_row(ctx, PAYOUT_METHODS, origin=back)]
        body = _kept(ctx, refused, kept)
        await ctx.send(card("referral_heading", texts("referral_title"), body), rows)
        return
    except DomainError:
        if DELETE_REFUSED:
            await _delete(ctx, message)
        raise
    ctx.conversation.finish()
    if await _delete(ctx, message):
        notice = texts("payout_details_saved", details=hint.hint)
    else:
        notice = texts("payout_details_saved_kept", details=hint.hint)
    await show_section(ctx, back, notice)


def _kept(ctx: UpdateContext, text: str, kept: bool) -> str:
    """The text, and under it the request to delete the message when the bot could not."""
    return f"{text}\n\n{ctx.texts('payout_details_delete_self')}" if kept else text


async def _delete(ctx: UpdateContext, message: Message) -> bool:
    """Deletes the customer's message; a message already gone counts as deleted."""
    try:
        await ctx.bot.delete_message(chat_id=message.chat.id, message_id=message.message_id)
    except TelegramBadRequest as error:
        return "message to delete not found" in error.message.lower()
    except TelegramAPIError:
        return False
    return True
