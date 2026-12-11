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
  deleted too (`DELETE_REFUSED`, owner question Q6), and so is the message of any other failure
  but a temporary one, which deletes nothing: the update is repeated. A message the bot could not
  delete is left to the customer with `payout_details_delete_self`. The details never reach logs, the conversation state, replies or keys.
- «Вывести» (`withdraw`): a method with saved details and its minimum within the balance, the
  amount (`withdraw_amount`, «Вывести всё»), the confirm screen (`withdraw_confirm`, owner
  question Q3, `CONFIRM_FIRST`) with the account shown, then «Отправить заявку» (`withdraw_send`).
  The send carries a request key minted with the confirm screen and the `updated_at` of the
  account shown: the port refuses the request when the details were saved again since.
- «Отменить заявку» (`withdraw_cancel`) on a request in work, with a key minted when drawn:
  a repeated tap gives the same result; a request the owner closed meanwhile says so.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import CallbackQuery, Message

from ..errors import (
    Conflict,
    InsufficientFunds,
    InvalidInput,
    NotFound,
    Stale,
    TemporaryFailure,
)
from ..look import EXTRA_ICONS
from ..models import Button, PayoutDetailsHint, PayoutMethod, ReferralInfo, WithdrawalRequest
from ..ports import Referrals
from ..texts import Html, html_escape
from . import Action, Expecting, OnAction, OnStable, ScreenDeps, UpdateContext, support
from .balance import parse_kopecks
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
    "AMOUNT",
    "CONFIRM_FIRST",
    "DELETE_REFUSED",
    "DETAILS",
    "PAYOUT_ASK",
    "PAYOUT_METHODS",
    "SECTION",
    "SHOW_WELCOME",
    "WITHDRAW",
    "WITHDRAW_CANCEL",
    "WITHDRAW_CONFIRM",
    "WITHDRAW_METHOD",
    "WITHDRAW_SEND",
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
WITHDRAW = "withdraw"
"""«Вывести»: data `origin`."""
WITHDRAW_METHOD = "withdraw_method"
"""A method of «Вывести»: data `m` and `origin`."""
AMOUNT = "withdraw_amount"
"""Name of the awaited amount; the conversation keeps `m` and `origin`."""
WITHDRAW_CONFIRM = "withdraw_confirm"
"""The confirm screen of an amount (also «Вывести всё»): data `m`, `a` and `origin`."""
WITHDRAW_SEND = "withdraw_send"
"""«Отправить заявку»: data `m`, `a`, `seen` (ISO time of the account shown), `key`, `origin`."""
WITHDRAW_CANCEL = "withdraw_cancel"
"""«Отменить заявку»: data `id`, `a` (its amount), `key` and `origin`."""
CONFIRM_FIRST = True
"""Owner question Q3 of row 3.11: a confirm screen with the amount and the account before the
request; without it the amount sends the request at once."""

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
    screens.callback_query.register(on_withdraw, OnAction(WITHDRAW))
    screens.callback_query.register(on_withdraw_method, OnAction(WITHDRAW_METHOD))
    screens.callback_query.register(on_withdraw_confirm, OnAction(WITHDRAW_CONFIRM))
    screens.callback_query.register(on_withdraw_send, OnAction(WITHDRAW_SEND))
    screens.callback_query.register(on_withdraw_cancel, OnAction(WITHDRAW_CANCEL))
    screens.message.register(on_amount, Expecting(AMOUNT), F.text, ~F.text.startswith("/"))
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
        parts += await _withdrawal_block(ctx, port, found, pending, rows, program_on=on)
        if _can_withdraw(ctx, found.referral_balance_kop, pending):
            withdraw = label("withdraw", texts("button_withdraw"))
            rows.append([ctx.button(withdraw, WITHDRAW, origin=back)])
        if pending is not None:
            cancel = label("withdraw_cancel", texts("button_withdraw_cancel"))
            key = ctx.request_key("withdraw_cancel")
            amount = pending.amount_kop
            rows.append(
                [ctx.button(cancel, WITHDRAW_CANCEL, id=pending.id, a=amount, key=key, origin=back)]
            )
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
    *,
    program_on: bool,
) -> list[str]:
    """The referral balance and what can be done with it now (spec 4.14)."""
    texts = ctx.texts
    settings = ctx.settings.referrals.withdrawal
    balance = found.referral_balance_kop
    parts = [section("referral_balance", texts("referral_balance"), rub(balance))]
    if not program_on:
        parts.append(texts("referral_program_off"))  # no new rewards at all
    elif found.payout == "withdrawal":
        parts.append(texts("referral_payout_withdrawal"))
    else:
        parts.append(texts("referral_payout_switched"))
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
        kept = not await _delete(ctx, message)
        await show_section(ctx, back, _kept(ctx, texts("withdraw_method_off"), kept))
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
    except TemporaryFailure:
        raise  # Telegram repeats the update; the repeat saves and deletes
    except Exception:
        # Whatever went wrong, the details must not stay in the chat behind an error screen.
        if not await _delete(ctx, message):
            body = texts("payout_details_delete_self")
            await ctx.send(card("referral_heading", texts("referral_title"), body))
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
    except (TelegramAPIError, PermissionError):
        # PermissionError: a session guard in front of the Bot API refused the call.
        return False
    return True


# «Вывести»


def _minimum(ctx: UpdateContext, method: str) -> int:
    return ctx.settings.referrals.withdrawal.min_kop.for_method(method)  # type: ignore[arg-type]


def _can_withdraw(ctx: UpdateContext, balance: int, pending: WithdrawalRequest | None) -> bool:
    """«Вывести» is offered: no request in work and the balance reaches a method's minimum."""
    methods = list(ctx.settings.referrals.withdrawal.methods)
    return (
        pending is None
        and bool(methods)
        and balance >= min(map(lambda m: _minimum(ctx, m), methods))
    )


async def _accounts(ctx: UpdateContext) -> dict[str, PayoutDetailsHint]:
    """Saved details of the methods the owner offers now, in the settings order."""
    methods = list(ctx.settings.referrals.withdrawal.methods)
    saved = {h.method: h for h in await _port(ctx).payout_details(ctx.scope, _customer_id(ctx))}
    return {m: saved[m] for m in methods if m in saved}


async def _balance(ctx: UpdateContext) -> int:
    return (await _port(ctx).info(ctx.scope, _customer_id(ctx))).referral_balance_kop


def _screen(ctx: UpdateContext, *parts: str | None) -> str:
    body = "\n\n".join(part for part in parts if part)
    return card("referral_heading", ctx.texts("referral_title"), body)


async def _no_details(ctx: UpdateContext, back: str) -> None:
    payout = label("payout", ctx.texts("button_payout_details"))
    rows = [[ctx.button(payout, PAYOUT_METHODS, origin=back)], nav_row(ctx, SECTION, origin=back)]
    await ctx.show(_screen(ctx, ctx.texts("withdraw_no_details")), rows)


async def on_withdraw(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    """The method to withdraw by: straight to the amount when only one fits."""
    back = str(action.data.get("origin", ""))
    port = _port(ctx)
    if await pending_withdrawal(ctx, port, _customer_id(ctx)) is not None:
        await show_section(ctx, back)
        return
    accounts = await _accounts(ctx)
    if not accounts:
        await _no_details(ctx, back)
        return
    balance = await _balance(ctx)
    offered = [m for m in accounts if _minimum(ctx, m) <= balance]
    if not offered:
        smallest = min(accounts, key=lambda m: _minimum(ctx, m))
        notice = ctx.texts(
            "withdraw_min", min=rub(_minimum(ctx, smallest)), method=method_title(ctx, smallest)
        )
        await show_section(ctx, back, notice)
        return
    if len(offered) == 1:
        await _ask_amount(ctx, offered[0], back, balance)
        return
    rows = [
        [ctx.button(_method_label(ctx, m, accounts[m].hint), WITHDRAW_METHOD, m=m, origin=back)]
        for m in offered
    ]
    rows.append(nav_row(ctx, SECTION, origin=back))
    await ctx.show(_screen(ctx, ctx.texts("payout_choose_method")), rows)


async def on_withdraw_method(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    back = str(action.data.get("origin", ""))
    method = _method(ctx, action.data.get("m"))
    if method is None:
        await show_section(ctx, back, ctx.texts("withdraw_method_off"))
        return
    await _ask_amount(ctx, method, back, await _balance(ctx))


async def _ask_amount(
    ctx: UpdateContext, method: str, back: str, balance: int, notice: str | None = None
) -> None:
    """The amount request with «Вывести всё»; the bot waits for the amount.

    When no amount can pass now (the balance below the method's minimum), the section instead:
    its withdrawal block says why."""
    if balance < _minimum(ctx, method):
        ctx.conversation.finish()
        await show_section(ctx, back)
        return
    texts = ctx.texts
    prompt = texts("withdraw_amount_prompt", amount=rub(balance), min=rub(_minimum(ctx, method)))
    rows: list[list[Button]] = []
    if balance >= _minimum(ctx, method):
        everything = texts("button_withdraw_all", amount=rub(balance))
        rows.append([ctx.button(everything, WITHDRAW_CONFIRM, m=method, a=balance, origin=back)])
    rows.append(nav_row(ctx, SECTION, origin=back))
    ctx.conversation.expect(AMOUNT, m=method, origin=back)
    await ctx.show(_screen(ctx, notice, prompt), rows)


def _amount_refusal(ctx: UpdateContext, method: str, amount: int, balance: int) -> str | None:
    """Why the amount cannot be withdrawn now, or None (spec 4.14)."""
    minimum = _minimum(ctx, method)
    if amount < minimum:
        return ctx.texts("withdraw_amount_low", min=rub(minimum))
    if amount > balance:
        return ctx.texts("withdraw_amount_high", amount=rub(balance))
    return None


async def on_amount(message: Message, ctx: UpdateContext) -> None:
    draft = ctx.conversation.draft
    back = str(draft.get("origin", ""))
    method = _method(ctx, draft.get("m"))
    if method is None:
        ctx.conversation.finish()
        await show_section(ctx, back, ctx.texts("withdraw_method_off"))
        return
    balance = await _balance(ctx)
    amount = parse_kopecks(message.text or "")
    if amount is None:
        await _ask_amount(ctx, method, back, balance, ctx.texts("withdraw_amount_invalid"))
        return
    refusal = _amount_refusal(ctx, method, amount, balance)
    if refusal is not None:
        await _ask_amount(ctx, method, back, balance, refusal)
        return
    ctx.conversation.finish()
    await _confirm(ctx, method, amount, back)


async def on_withdraw_confirm(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    """«Вывести всё»: the confirm screen of the amount on the button, checked again."""
    back = str(action.data.get("origin", ""))
    method = _method(ctx, action.data.get("m"))
    amount = action.data.get("a")
    if method is None or not isinstance(amount, int):
        await show_section(ctx, back, ctx.texts("withdraw_method_off"))
        return
    balance = await _balance(ctx)
    refusal = _amount_refusal(ctx, method, amount, balance)
    if refusal is not None:
        await _ask_amount(ctx, method, back, balance, refusal)
        return
    ctx.conversation.finish()
    await _confirm(ctx, method, amount, back)


async def _confirm(
    ctx: UpdateContext, method: str, amount: int, back: str, notice: str | None = None
) -> None:
    """The amount and the account it goes to; the send button keeps what was shown (Q3)."""
    hint = (await _accounts(ctx)).get(method)
    if hint is None:
        await _no_details(ctx, back)
        return
    key = ctx.request_key("withdraw")
    seen = hint.updated_at.isoformat()
    if not CONFIRM_FIRST:
        await _send(ctx, method, amount, hint.updated_at, key, back)
        return
    texts = ctx.texts
    title = method_title(ctx, method)
    body = texts("withdraw_confirm", amount=rub(amount), method=title, details=hint.hint)
    send = texts("button_withdraw_confirm")
    rows = [
        [ctx.button(send, WITHDRAW_SEND, m=method, a=amount, seen=seen, key=key, origin=back)],
        nav_row(ctx, SECTION, origin=back),
    ]
    await ctx.show(_screen(ctx, notice, body), rows)


async def on_withdraw_send(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    data = action.data
    back = str(data.get("origin", ""))
    method = _method(ctx, data.get("m"))
    amount, seen, key = data.get("a"), data.get("seen"), data.get("key")
    if method is None:
        await show_section(ctx, back, ctx.texts("withdraw_method_off"))
        return
    if not (isinstance(amount, int) and isinstance(seen, str) and isinstance(key, str)):
        raise NotFound()
    await _send(ctx, method, amount, datetime.fromisoformat(seen), key, back)


async def _send(
    ctx: UpdateContext, method: str, amount: int, seen: datetime, key: str, back: str
) -> None:
    """The request; each refusal leads to the screen where it can be put right (spec 4.14)."""
    texts = ctx.texts
    port = _port(ctx)
    try:
        request = await port.request_withdrawal(
            ctx.scope,
            _customer_id(ctx),
            method,
            amount,
            seen,
            key,  # type: ignore[arg-type]
        )
    except InsufficientFunds:
        await _ask_fresh_amount(ctx, method, amount, back)
        return
    except Conflict as error:
        if error.code == "payout_details_changed":
            await _confirm(ctx, method, amount, back, texts("withdraw_details_changed"))
            return
        await show_section(ctx, back, texts("withdraw_one_at_a_time"))
        return
    except InvalidInput as error:
        if error.code == "withdrawal_below_min":
            await _ask_fresh_amount(ctx, method, amount, back)
        elif error.code == "payout_details_missing":
            await _no_details(ctx, back)
        else:
            await show_section(ctx, back, texts("withdraw_method_off"))
        return
    # A repeat by key returns the request as it was made: it is new only while it is in work.
    now = await pending_withdrawal(ctx, port, _customer_id(ctx))
    if now is None or now.id != request.id:
        await show_section(ctx, back)
        return
    created = texts(
        "withdraw_created", amount=rub(request.amount_kop), method=method_title(ctx, request.method)
    )
    await show_section(ctx, back, created)


async def _ask_fresh_amount(ctx: UpdateContext, method: str, amount: int, back: str) -> None:
    """The balance or the minimum changed after the amount: the request with fresh numbers."""
    balance = await _balance(ctx)
    await _ask_amount(ctx, method, back, balance, _amount_refusal(ctx, method, amount, balance))


# «Отменить заявку»


async def on_withdraw_cancel(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
    """Cancels the request in work; the hold goes back to the referral balance (spec 4.14)."""
    back = str(action.data.get("origin", ""))
    withdrawal_id, key = action.data.get("id"), action.data.get("key")
    if not (isinstance(withdrawal_id, str) and isinstance(key, str)):
        raise NotFound()
    port = _port(ctx)
    customer_id = _customer_id(ctx)
    texts = ctx.texts
    try:
        request = await port.cancel_withdrawal(ctx.scope, customer_id, withdrawal_id, key)
    except Stale as stale:
        # The button's own request: cancelled before (another screen), or decided by the owner,
        # whose decision came as a notice.
        amount = action.data.get("a")
        if stale.code == "withdrawal_cancelled" and isinstance(amount, int):
            notice = texts("withdraw_cancelled", amount=rub(amount))
        else:
            notice = texts("withdraw_already_decided")
        await show_section(ctx, back, notice)
        return
    await show_section(ctx, back, texts("withdraw_cancelled", amount=rub(request.amount_kop)))
