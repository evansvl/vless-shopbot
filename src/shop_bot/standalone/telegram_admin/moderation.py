"""Device moderation and the owner's notice buttons (row 3.7, commit 9) [S], from the shipap bot.

Warn, block, unblock and remove a warning from the user card: `execute`
(`admin_user_moderate`), `prompt` and `save` (kind «moderation») of the shipap bot's `admin_flow.py`.
Each opens a confirmation with the reason the old bot wrote; nothing changes until «Сохранить»,
which sends the key of the reviewed draft to `BotAdmin.bot_user_moderate`.

The buttons of the owner's device alerts lead to the same confirmation (design 9):
- `a:adm.unlink.warn:<event>`, `a:adm.unlink.block:<event>` of `alerts.py` and the signed
  `hw1:w:` and `hw1:b:` of `NotificationService` (`adapter.py` of the old bot): the server
  checks the event with `bot_owner_device_notice` (the owner with `device_unlinks_manage`) and
  names its user, never the button;
- `a:adm.user:<account>` and `hw1:p:` open the user card.
All of them are behind the router's `IsAdmin`, and the server checks every call again.
"""

from __future__ import annotations

from typing import Any

from aiogram import Router
from aiogram.filters import Filter
from aiogram.types import CallbackQuery

from vless_shopbot_core.conversations import Action, OnAction
from vless_shopbot_core.middleware import UpdateContext
from vless_shopbot_core.notice_callbacks import parse_owner_notice_callback

from .host import AdminHost
from .render import esc, field
from .users import USER, ShowUser, draft_key, target_of

MODERATE, SAVE = "adm.mod", "adm.mod.save"
WARN, BLOCK, USER_NOTICE = "adm.unlink.warn", "adm.unlink.block", "adm.user"
CAPABILITY = "device_unlinks_manage"
LABELS = {
    "warn": "Предупредить пользователя",
    "block": "Заблокировать отвязку устройств",
    "unblock": "Разблокировать отвязку устройств",
    "remove_warning": "Снять одно предупреждение",
}


def reason(operation: str, target: str, event: str | None = None) -> str:
    """The audit reason of the old bot (`AdminFlow.prompt`, kind «moderation»)."""
    text = f"Подтверждение действия {operation} в карточке пользователя {target} через Telegram"
    return text + ("; событие отвязки " + event if event else "")


class Notice(Filter):
    """An owner's notice button: the stable `a:adm.*` ones or a signed `hw1:` one.

    Passes `notice=(operation, id, kind)`: operation `w`, `b` or `p`; kind "event" for an
    unlink event id (checked by the server), "account" for the id of `a:adm.user`. A forged
    `hw1:` signature, or one made with another secret, does not match.
    """

    def __init__(self, secret: str | None):
        self.secret = secret

    async def __call__(
        self, query: CallbackQuery, action: Action | None = None, ctx: UpdateContext | None = None
    ) -> bool | dict[str, Any]:
        notice = None
        if action is not None and action.stable and isinstance(action.data.get("id"), str):
            stable = {WARN: ("w", "event"), BLOCK: ("b", "event"), USER_NOTICE: ("p", "account")}
            if action.name in stable:
                operation, kind = stable[action.name]
                notice = (operation, action.data["id"], kind)
        elif action is None and self.secret:
            signed = parse_owner_notice_callback(query.data, self.secret)
            notice = (signed[0], signed[1], "event") if signed else None
        if notice is None or ctx is None:
            return False
        await ctx.answer()
        return {"notice": notice}


async def card_buttons(host: AdminHost, result: dict[str, Any], target: str) -> list:
    """The moderation rows of the user card (`user_detail`)."""
    moderation = result.get("moderation")
    if not moderation or not result.get("can_moderate") or not await host.allowed(CAPABILITY):
        return []
    blocked = bool(moderation.get("unlink_blocked"))
    rows = [
        [host.button("Предупредить", MODERATE, icon="warn", target=target, op="warn")],
        [
            host.button(
                "Разблокировать отвязку" if blocked else "Блокировать отвязку",
                MODERATE,
                icon="unblock" if blocked else "block",
                style="danger",
                target=target,
                op="unblock" if blocked else "block",
            )
        ],
    ]
    if moderation.get("current_warnings", 0) > 0:
        rows.append(
            [
                host.button(
                    "Снять предупреждение",
                    MODERATE,
                    icon="remove_warning",
                    target=target,
                    op="remove_warning",
                )
            ]
        )
    return rows


def register(router: Router, console: Any, open_user: ShowUser, secret: str | None) -> None:
    async def allowed(host: AdminHost, capability: str = CAPABILITY) -> bool:
        host.ctx.conversation.finish()
        if await host.allowed(capability):
            return True
        await host.unavailable()
        return False

    async def review(host: AdminHost, target: str, operation: str, event: str | None) -> None:
        detail = await host.call("bot_user_detail", target)
        if not detail.get("can_moderate"):
            await host.unavailable()
            return
        why = reason(operation, target, event)
        save = host.button(
            "Сохранить",
            SAVE,
            icon="save",
            style="danger" if operation == "block" else "success",
            target=target,
            op=operation,
            reason=why,
            key=draft_key("moderation"),
        )
        body = [field("Действие", LABELS[operation]), field("Аккаунт получателя", target)]
        await host.show("confirm_heading", "Проверьте изменение", body, [[save]])

    async def moderate(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        target, operation = target_of(action), action.data.get("op")
        if not await allowed(host):
            return
        if target is None or operation not in LABELS:
            await host.stale()
            return
        await review(host, target, operation, None)

    async def save(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        target, operation = target_of(action), action.data.get("op")
        why, key = action.data.get("reason"), action.data.get("key")
        if not await allowed(host):
            return
        if target is None or operation not in LABELS or not isinstance(why, str) or not key:
            await host.stale()
            return
        state = (
            await host.call("bot_user_moderate", target, operation, why, key, confirmed=True) or {}
        )
        await host.show(
            "success_heading",
            "Ограничение сохранено",
            [
                field(
                    "Предупреждения",
                    f"{state.get('current_warnings', 0)}/2 · всего: {state.get('total_warnings', 0)}",
                ),
                field(
                    "Отвязка устройств",
                    "заблокирована" if state.get("unlink_blocked") else "разрешена",
                ),
                esc("Оплаченный доступ, покупки и продления доступны. Причина записана в журнал."),
            ],
            [[host.button("Карточка пользователя", USER, icon="profile", target=target)]],
        )

    async def notice(
        query: CallbackQuery, ctx: UpdateContext, notice: tuple[str, str, str]
    ) -> None:
        host = AdminHost(ctx, console)
        operation, identifier, kind = notice
        if kind == "account":
            # `a:adm.user:<account>`: a plain card, no event to check.
            if not await allowed(host, "users_read"):
                return
            if not identifier.isdecimal() or len(identifier) > 19:
                await host.stale()
                return
            await open_user(host, identifier)
            return
        if not await allowed(host):
            return
        found = await host.call("bot_owner_device_notice", identifier)
        target, event = str(found["account_id"]), str(found["event_id"])
        if operation == "p":
            if await allowed(host, "users_read"):
                await open_user(host, target)
            return
        await review(host, target, "warn" if operation == "w" else "block", event)

    callback = router.callback_query
    callback.register(moderate, OnAction(MODERATE))
    callback.register(save, OnAction(SAVE))
    callback.register(notice, Notice(secret))
