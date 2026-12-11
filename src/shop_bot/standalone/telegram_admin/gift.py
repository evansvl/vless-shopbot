"""«Подарить доступ» in the user card (row 3.7, commit 9) [M], from the shipap bot.

The gift of the shipap bot's `admin_flow.py` (`execute`: `admin_user_gift`, `admin_gift_product`;
`parse_value("days")`; `save`, kind «gift»): a product, a number of days, a review, then
`BotAdmin.bot_grant` with the idempotency key of the reviewed draft. The key is made once, when
the review is shown, and kept in the data of «Сохранить»: a second press, or two presses at the
same moment, send the same key, and the server (`AdminOperations.grant` under the account's row
lock, `_prior`) grants once. Owner only: `subscriptions_manage`.
"""

from __future__ import annotations

import re
from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from vless_shopbot_core.conversations import Action, Expecting, OnAction
from vless_shopbot_core.middleware import UpdateContext

from . import texts
from .host import AdminHost
from .render import esc, field
from .users import USER, draft_key, target_of

GIFT, PRODUCT, SAVE = "adm.gift", "adm.gift.product", "adm.gift.save"
DAYS_INPUT = "adm.gift.days"
CAPABILITY = "subscriptions_manage"
MAX_DAYS = 3660
DAYS_ERROR = f"Введите число дней: от 1 до {MAX_DAYS}."


DAYS = re.compile(r"[0-9]{1,4}", re.ASCII)
"""Days as the owner types them: ASCII digits only, short (no exponent, no huge strings)."""


def parse_days(text: str) -> int:
    """Days of a gift: ASCII digits only, 1 to 3660 (`parse_value("days")`); else `ValueError`."""
    if not DAYS.fullmatch(text) or not 1 <= int(text) <= MAX_DAYS:
        raise ValueError(DAYS_ERROR)
    return int(text)


def _product(action: Action | dict) -> str | None:
    data = action.data if isinstance(action, Action) else action
    product = data.get("product")
    return product if isinstance(product, str) and 1 <= len(product) <= 64 else None


async def card_buttons(host: AdminHost, result: dict[str, Any], target: str) -> list:
    """The row of the user card (`user_detail`)."""
    if not await host.allowed(CAPABILITY):
        return []
    return [[host.button("Подарить доступ", GIFT, icon="gift", target=target)]]


def register(router: Router, console: Any) -> None:
    async def allowed(host: AdminHost, *, keep_input: bool = False) -> bool:
        if not keep_input:
            host.ctx.conversation.finish()
        if await host.allowed(CAPABILITY):
            return True
        await host.unavailable()
        return False

    async def products(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        target = target_of(action)
        if not await allowed(host):
            return
        if target is None:
            await host.stale()
            return
        result = await host.call("bot_products")
        rows = [
            [
                host.button(
                    str(item.get("name") or item["id"])[:60],
                    PRODUCT,
                    icon="subscription",
                    target=target,
                    product=str(item["id"]),
                    name=str(item.get("name") or item["id"])[:200],
                )
            ]
            for item in result.get("items") or []
            if item.get("available")
        ]
        await host.show(
            "gift",
            "Подарить доступ",
            [
                esc(
                    "Выберите тариф подарочной подписки. Действующие оплаченные подписки "
                    "сохраняются."
                )
            ],
            [*rows, [host.button(texts.BACK, USER, icon="back", target=target)]],
        )

    async def ask_days(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        target, product = target_of(action), _product(action)
        if not await allowed(host):
            return
        if target is None or product is None:
            await host.stale()
            return
        name = str(action.data.get("name") or product)
        ctx.conversation.expect(DAYS_INPUT, target=target, product=product, title=name)
        await host.show(
            "gift",
            "Подарить доступ",
            [esc(f"Сколько дней добавить в подарок? От 1 до {MAX_DAYS}.")],
        )

    async def on_days(message: Message, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        draft = dict(ctx.conversation.draft)
        if not await allowed(host, keep_input=True):
            return
        target, product = draft.get("target"), _product(draft)
        if not isinstance(target, str) or product is None:
            ctx.conversation.finish()
            await host.stale()
            return
        try:
            days = parse_days((message.text or "").strip())
        except ValueError as error:
            await host.show("error_heading", texts.CHECK_TITLE, [esc(error)])
            return
        ctx.conversation.finish()
        save = host.button(
            "Сохранить",
            SAVE,
            icon="save",
            style="success",
            target=target,
            product=product,
            days=days,
            key=draft_key("gift"),
        )
        body = [
            field("Тариф", draft.get("title") or product),
            field("Дней в подарок", days),
            field("Аккаунт получателя", target),
        ]
        await host.show("confirm_heading", "Проверьте изменение", body, [[save]])

    async def save(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        target, product = target_of(action), _product(action)
        days, key = action.data.get("days"), action.data.get("key")
        if not await allowed(host):
            return
        if target is None or product is None or type(days) is not int or not isinstance(key, str):
            await host.stale()
            return
        await host.call("bot_grant", target, product, days, key, texts.AUDIT_REASON, confirmed=True)
        await host.show(
            "success_heading",
            "Подарок сохранён",
            [
                esc(
                    "Дни сохранены. Доступ подключается через общую очередь; оплаченные подписки "
                    "сохранены."
                )
            ],
            [[host.button("Карточка пользователя", USER, icon="profile", target=target)]],
        )

    callback = router.callback_query
    callback.register(products, OnAction(GIFT))
    callback.register(ask_days, OnAction(PRODUCT))
    callback.register(save, OnAction(SAVE))
    router.message.register(on_days, Expecting(DAYS_INPUT), F.text, ~F.text.startswith("/"))
