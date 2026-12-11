"""Cabinet login from the bot: `/start web_<token>` and «Подтвердить вход» (row 3.7, design 5).

The web cabinet starts a login with `TelegramAuth.begin_deep_link` and sends the user to
`t.me/<bot>?start=web_<token>`. This router shows the code of that login and a button that
approves it for the user who pressed it, exactly once (a Lua script in `TelegramAuth`).

- The button is a menu button (`m:<token>` of the user's conversation) holding the login token,
  so the login token never appears in callback data, and another user's press is unknown.
- Only the exact start link matches: `/start web_` and 32 to 64 URL-safe characters.
- The logs carry a short digest of the login token, never the token.
- The router is an extra router of `ShopApp`: the channel gate of the shop does not apply, a
  banned customer gets the ban screen from the shop middleware before any handler.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from aiogram import Router
from aiogram.filters import Filter
from aiogram.types import Message

from vless_shopbot_core.conversations import Action, OnAction
from vless_shopbot_core.errors import DomainError as AuthError
from vless_shopbot_core.middleware import UpdateContext
from vless_shopbot_infrastructure.security import digest

log = logging.getLogger(__name__)

START = re.compile(r"/start(?:@\w+)? web_([A-Za-z0-9_-]{32,64})")
"""The start link of a cabinet login, matched in full."""
APPROVE = "cab.approve"
_UNAVAILABLE = frozenset({"protection_unavailable", "telegram_auth_unavailable"})


def _tag(token: str) -> str:
    """What the logs say about a login token: enough to match lines, not to use it."""
    return digest(token)[:12]


class _StartLink(Filter):
    """A private `/start web_<token>` message; the token reaches the handler as `login`."""

    async def __call__(self, event: Any) -> bool | dict[str, str]:
        if not isinstance(event, Message) or event.text is None:
            return False
        match = START.fullmatch(event.text)
        return {"login": match[1]} if match else False


def cabinet_router(accounts: Any) -> Router:
    """The login router over the runtime's `Accounts`; without them the login is unavailable."""
    from vless_shopbot_infrastructure.telegram_auth import TelegramAuth

    router = Router(name="standalone.cabinet")

    async def prompt(message: Message, ctx: UpdateContext, login: str) -> None:
        if accounts is None:
            await ctx.send(ctx.texts("web_login_unavailable"))
            return
        try:
            flow = await asyncio.to_thread(TelegramAuth(accounts).deep_link_prompt, login)
        except AuthError as error:
            log.info(
                "operation=cabinet_login result=refused reason=%s login=%s",
                error.code,
                _tag(login),
            )
            key = "web_login_unavailable" if error.code in _UNAVAILABLE else "web_login_expired"
            await ctx.send(ctx.texts(key))
            return
        log.info("operation=cabinet_login result=prompt login=%s", _tag(login))
        button = ctx.button(ctx.texts("button_web_login"), APPROVE, login=login)
        await ctx.send(ctx.texts("web_login_prompt", code=str(flow["code"])), [[button]])

    async def approve(query: Any, ctx: UpdateContext, action: Action) -> None:
        login = str(action.data.get("login", ""))
        user = ctx.user
        assert user is not None  # a callback query always has a sender
        try:
            approved = await asyncio.to_thread(
                TelegramAuth(accounts).approve_deep_link, login, user.id, user.username
            )
        except AuthError as error:
            log.warning(
                "operation=cabinet_login result=failed reason=%s login=%s",
                error.code,
                _tag(login),
            )
            await ctx.answer(ctx.texts("web_login_failed"), alert=True)
            return
        if not approved:
            log.info("operation=cabinet_login result=stale login=%s", _tag(login))
            await ctx.answer(ctx.texts("web_login_stale"), alert=True)
            return
        log.info("operation=cabinet_login result=approved login=%s", _tag(login))
        await ctx.answer(ctx.texts("web_login_done_alert"))
        await ctx.show(ctx.texts("web_login_done"))

    router.message.register(prompt, _StartLink())
    if accounts is not None:
        router.callback_query.register(approve, OnAction(APPROVE, answers=True))
    return router
