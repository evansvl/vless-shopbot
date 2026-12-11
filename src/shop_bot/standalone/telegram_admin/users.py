"""Users in the Telegram admin (row 3.7, commit 9), from the shipap bot.

Search, the user card with its sections and pages, invitees and a message to the user: the
`users`, `user_detail` and `execute` branches of the shipap bot's `admin_flow.py`. Every value of a
user is escaped (`render.py`).

Drafts no longer live in process memory: the awaited text is the conversation's input
(`expect`), the reviewed draft is the data of its «Сохранить» menu button, with an idempotency
key made when the review is shown. Both live in this user's Redis state for `MENU_TTL`, so a
restart keeps them, a button of another user is unknown, and a second press of «Сохранить»
repeats the same key, which the server turns into one operation.
"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from vless_shopbot_core.conversations import Action, Expecting, OnAction
from vless_shopbot_core.middleware import UpdateContext

from . import texts
from .content import telegram_content
from .host import AdminHost
from .render import Html, esc, field, money, nodes_html

USERS, USERS_PAGE, USER, INVITEES = "adm.users", "adm.users.page", "adm.user", "adm.user.inv"
MESSAGE, SAVE_MESSAGE = "adm.user.msg", "adm.user.msg.save"
QUERY_INPUT, MESSAGE_INPUT = "adm.users.q", "adm.user.msg.in"

SECTIONS = (
    ("subscriptions", "Подписки", "subscriptions"),
    ("payments", "Платежи", "history"),
    ("ledger", "Бонусные операции", "bonuses"),
    ("devices", "Устройства", "devices"),
    ("agreements", "Автопродления", "recurring"),
    ("orders", "Заказы", "order"),
    ("sessions", "Сеансы", "profile"),
    ("blocks", "Ограничения", "cancel"),
    ("credit_ledger", "Денежные операции", "cash"),
    ("aliases", "Объединённые аккаунты", "link"),
    ("audit", "Журнал действий", "admin"),
)
LABELS = {
    "id": "ID",
    "name": "Название",
    "status": "Статус",
    "state": "Состояние",
    "amount": "Сумма",
    "currency": "Валюта",
    "expiry": "До",
    "created_at": "Дата",
    "kind": "Операция",
    "expires_at": "До",
    "operation": "Операция",
    "devices_limit": "Лимит устройств",
    "next_charge_at": "Следующее списание",
    "revoked_at": "Отозван",
    "ends_at": "До",
    "count": "Попыток",
    "threshold": "Порог",
    "rule": "Правило",
    "active": "Активно",
    "old_id": "Прежний ID",
    "actor_id": "Администратор",
    "action": "Действие",
    "target": "Объект",
    "reason": "Причина",
}
"""Fields of a section row shown on the card, and their labels (`user_detail`)."""


CardButtons = Callable[[AdminHost, dict[str, Any], str], Awaitable[list]]
"""Rows an action adds to the user card: `(host, bot_user_detail result, target)`."""
ShowUser = Callable[[AdminHost, str], Awaitable[None]]
"""Shows the card of a user (`users_read` checked by the caller)."""


def identity(item: dict[str, Any]) -> str:
    if item.get("telegram_username"):
        return "@" + str(item["telegram_username"])
    return str(item.get("email") or item.get("telegram_id") or item.get("id"))


def target_of(action: Action) -> str | None:
    """The user a button is about: digits only, as the console expects."""
    target = action.data.get("target")
    return target if isinstance(target, str) and target.isdecimal() and len(target) <= 19 else None


def page_of(action: Action) -> int:
    page = action.data.get("page", 1)
    return page if type(page) is int and 1 <= page <= 10_000 else 1


def pages(host: AdminHost, result: dict[str, Any], action: str, **data: Any) -> list:
    """«Предыдущая» and «Следующая» (`AdminFlow.pages`)."""
    page, total = int(result.get("page", 1)), int(result.get("total", 0))
    size = int(result.get("page_size") or result.get("limit") or 10) or 10
    row = []
    if page > 1:
        row.append(host.button(texts.PREVIOUS, action, icon="prev", **data, page=page - 1))
    if page * size < total:
        row.append(host.button(texts.NEXT, action, icon="next", **data, page=page + 1))
    return row


def draft_key(kind: str) -> str:
    """The idempotency key of one reviewed draft: a second press of «Сохранить» repeats it."""
    return f"bot-{kind}:{secrets.token_urlsafe(16)}"


def card_lines(result: dict[str, Any], selected: str | None) -> list[Html]:
    account = result["account"]
    currency = account.get("credit_currency") or "RUB"
    lines = [
        field("Внутренний ID", account.get("id")),
        field("Telegram ID", account.get("telegram_id") or "не привязан"),
        field("Email", account.get("email") or "не указан"),
        field("Бонусы", money(account.get("bonus_balance"))),
        field("Денежные средства", money(account.get("credit_available"), currency)),
        field("Зарезервировано", money(account.get("credit_reserved"), currency)),
        field("Email подтверждён", "да" if account.get("email_verified") else "нет"),
    ]
    if account.get("telegram_username"):
        lines.insert(2, field("Telegram", "@" + str(account["telegram_username"])))
    if "active_subscriptions_total" in result:
        lines.append(field("Активные подписки", result["active_subscriptions_total"]))
    if "inviter" in result:
        inviter = result["inviter"]
        lines.append(field("Пригласил", identity(inviter) if inviter else "нет"))
    if referral := result.get("referral"):
        lines += [
            field("Реферальный баланс", money(referral.get("balance"))),
            field("Всего заработано", money(referral.get("earned_total"))),
            field("Приглашено", referral.get("invited_total", 0)),
        ]
    if moderation := result.get("moderation"):
        lines += [
            field(
                f"Отвязки за {moderation.get('month', 'текущий месяц')} · МСК",
                moderation.get("unlink_month", 0),
            ),
            field("Отвязки за всё время", moderation.get("unlink_total", 0)),
            field(
                "По одному · за месяц",
                f"{moderation.get('unlink_individual_month', 0)} · всего: "
                f"{moderation.get('unlink_individual_total', 0)}",
            ),
            field(
                "Все устройства · за месяц",
                f"{moderation.get('unlink_bulk_month', 0)} · всего: "
                f"{moderation.get('unlink_bulk_total', 0)}",
            ),
            field(
                "Предупреждения",
                f"{moderation.get('current_warnings', 0)}/2 · всего: "
                f"{moderation.get('total_warnings', 0)}",
            ),
            field(
                "Отвязка устройств",
                "заблокирована" if moderation.get("unlink_blocked") else "разрешена",
            ),
        ]
        if moderation.get("unlink_unknown_total") or moderation.get("unlink_unknown_month"):
            lines.append(
                field(
                    "Без сохранённого способа · за месяц",
                    f"{moderation.get('unlink_unknown_month', 0)} · всего: "
                    f"{moderation.get('unlink_unknown_total', 0)}",
                )
            )
    aliases = (result.get("identities") or {}).get("aliases") or []
    if aliases:
        lines.append(field("Прежние ID", ", ".join(str(item) for item in aliases[:20])))
    for key, title, _ in SECTIONS:
        if key not in result or selected and key != selected:
            continue
        section = result.get(key) or {}
        if not selected:
            total = section.get("total", 0) if isinstance(section, dict) else len(section)
            lines.append(field(title, total))
            continue
        items = section.get("items", []) if isinstance(section, dict) else section
        lines += [Html(""), esc(title)]
        for item in items[:5]:
            shown = [
                f"{LABELS[name]}: {str(value)[:80]}"
                for name, value in (item.items() if isinstance(item, dict) else ())
                if name in LABELS
            ]
            lines.append(esc(" · ".join(shown)))
        if not items:
            lines.append(esc("Нет записей"))
    return lines


def register(router: Router, console: Any, extras: Sequence[CardButtons] = ()) -> ShowUser:
    """Users, the card, invitees and the message to a user on the admin router.

    Each of `extras` gives the card rows of a later action (the gift, moderation). Returns the
    card screen for the buttons of the owner's notices.
    """

    async def allowed(host: AdminHost, capability: str, *, keep_input: bool = False) -> bool:
        if not keep_input:
            host.ctx.conversation.finish()
        if await host.allowed(capability):
            return True
        await host.unavailable()
        return False

    async def ask_query(query: CallbackQuery, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host, "users_read"):
            return
        ctx.conversation.expect(QUERY_INPUT)
        await host.show(
            "users_heading",
            "Пользователи",
            [esc("Введите внутренний ID, Telegram ID, @username или email пользователя.")],
        )

    async def results(host: AdminHost, text: str, page: int) -> None:
        result = await host.call("bot_users_search", text, page=page, limit=8)
        rows = [
            [host.button(identity(item)[:80], USER, icon="subscription", target=str(item["id"]))]
            for item in result.get("items") or []
        ]
        rows.append(pages(host, result, USERS_PAGE, query=text))
        body = [field("Найдено", result.get("total", 0)), field("Запрос", text)]
        await host.show("users_heading", "Пользователи", body, rows)

    async def on_query(message: Message, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host, "users_read"):
            return
        text = (message.text or "").strip()
        if not 1 <= len(text) <= 320:
            ctx.conversation.expect(QUERY_INPUT)
            await host.show("error_heading", texts.CHECK_TITLE, [esc("Введите ID или email.")])
            return
        await results(host, text, 1)

    async def results_page(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        text = action.data.get("query")
        if not await allowed(host, "users_read"):
            return
        if not isinstance(text, str):
            await host.stale()
            return
        await results(host, text, page_of(action))

    async def show_user(host: AdminHost, target: str, section: str | None, page: int) -> None:
        result = await host.call("bot_user_detail", target, page=page, limit=5)
        rows = [
            [host.button(title, USER, icon=icon, target=target, section=key)]
            for key, title, icon in SECTIONS
            if key in result
        ]
        if "referral" in result:
            rows.append([host.button("Приглашённые", INVITEES, icon="invitees", target=target)])
        for extra in extras:
            rows += await extra(host, result, target)
        if await host.allowed("messages_write"):
            rows.append(
                [host.button("Сообщение пользователю", MESSAGE, icon="message", target=target)]
            )
        if section and isinstance(result.get(section), dict):
            rows.append(pages(host, result[section], USER, target=target, section=section))
        elif not section:
            biggest = max(
                (v for k, v in result.items() if k != "account" and isinstance(v, dict)),
                key=lambda v: v.get("total", 0) if isinstance(v.get("total", 0), int) else 0,
                default={},
            )
            rows.append(pages(host, biggest, USER, target=target))
        await host.show(
            "users_heading", "Карточка пользователя", card_lines(result, section), rows, back=USERS
        )

    async def user(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        target = target_of(action)
        if not await allowed(host, "users_read"):
            return
        section = action.data.get("section")
        if target is None or section is not None and section not in {k for k, _, _ in SECTIONS}:
            await host.stale()
            return
        await show_user(host, target, section, page_of(action))

    async def invitees(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        target = target_of(action)
        if not await allowed(host, "users_read"):
            return
        if target is None:
            await host.stale()
            return
        result = await host.call("bot_user_invitees", target, page=page_of(action), limit=10)
        body = [field("Приглашено", result.get("total", 0))]
        rows = []
        for item in result.get("items") or []:
            name = identity(item)
            body.append(esc(f"{name} · ID {item.get('id')}"))
            rows.append([host.button(name[:80], USER, icon="profile", target=str(item["id"]))])
        rows.append(pages(host, result, INVITEES, target=target))
        await host.show("users_heading", "Приглашённые пользователи", body, rows, back=USERS)

    # A message to the user

    async def ask_message(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        target = target_of(action)
        if not await allowed(host, "messages_write"):
            return
        if target is None:
            await host.stale()
            return
        ctx.conversation.expect(MESSAGE_INPUT, target=target)
        await host.show(
            "message",
            "Сообщение пользователю",
            [esc("Введите сообщение пользователю с нужным форматированием.")],
        )

    async def on_message(message: Message, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        target = ctx.conversation.draft.get("target")
        if not await allowed(host, "messages_write", keep_input=True):
            return
        if not isinstance(target, str):
            await host.stale()
            return
        try:
            nodes = telegram_content(message)
        except ValueError as error:
            await host.show("error_heading", texts.CHECK_TITLE, [esc(error)])
            return
        ctx.conversation.finish()
        save = host.button(
            "Сохранить",
            SAVE_MESSAGE,
            icon="save",
            style="success",
            target=target,
            nodes=nodes,
            key=draft_key("message"),
        )
        body = [field("Аккаунт получателя", target), Html(""), nodes_html(nodes)]
        await host.show("confirm_heading", "Проверьте изменение", body, [[save]])

    async def save_message(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        target, key = target_of(action), action.data.get("key")
        if not await allowed(host, "messages_write"):
            return
        if target is None or not isinstance(key, str):
            await host.stale()
            return
        await host.call(
            "bot_message",
            target,
            list(action.data.get("nodes") or []),
            key,
            texts.AUDIT_REASON,
            confirmed=True,
        )
        await host.show(
            "success_heading",
            "Сообщение сохранено",
            [esc("Сообщение поставлено в общую очередь уведомлений пользователя.")],
            [[host.button("Карточка пользователя", USER, icon="profile", target=target)]],
        )

    callback = router.callback_query
    callback.register(ask_query, OnAction(USERS))
    callback.register(results_page, OnAction(USERS_PAGE))
    callback.register(user, OnAction(USER))
    callback.register(invitees, OnAction(INVITEES))
    callback.register(ask_message, OnAction(MESSAGE))
    callback.register(save_message, OnAction(SAVE_MESSAGE))
    router.message.register(on_query, Expecting(QUERY_INPUT), F.text, ~F.text.startswith("/"))
    router.message.register(on_message, Expecting(MESSAGE_INPUT), F.text, ~F.text.startswith("/"))

    async def open_user(host: AdminHost, target: str) -> None:
        await show_user(host, target, None, 1)

    return open_user
