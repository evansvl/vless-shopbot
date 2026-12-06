"""UTM links in the Telegram admin and recording `/start utm_*` (row 3.7, commit 12).

From the shipap bot: `AdminFlow.utm` of `sunrise_bot/admin_flow.py` (list, stats, a new link in
four text steps) and the `/start utm_*` branch of `BotApplication.message` in `adapter.py`.

`/start utm_<token>` is recorded by `utm_router`, outside the admin: it is every customer's
start. Its handler records the start in a thread and raises `SkipHandler`, so the core's
`/start` still answers with the main menu; a failed record is logged and never blocks it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from typing import Any

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.types import CallbackQuery, Message

from vless_shopbot_core.conversations import Action, Expecting, OnAction
from vless_shopbot_core.middleware import UpdateContext

from . import texts
from .host import AdminHost
from .render import Html, esc, field, money

log = logging.getLogger(__name__)

LIST, STATS, CREATE, SAVE = "adm.utm", "adm.utm.stats", "adm.utm.new", "adm.utm.save"
INPUT = "adm.utm.in"
READ, WRITE = "campaigns_read", "campaigns_write"
START = re.compile(r"/start(?:@\w+)? (utm_[A-Za-z0-9_-]{1,64})")
STEPS = (
    ("name", "Название", "Введите название ссылки."),
    ("source", "Источник", "Источник трафика, например telegram."),
    ("medium", "Тип размещения", "Тип размещения, например post."),
    ("campaign", "Кампания", "Название кампании."),
)


def utm_router(console: Any) -> Router:
    """Records `/start utm_*` of any customer, then lets the core answer `/start`."""
    router = Router(name="standalone.utm")

    async def record(message: Message, ctx: UpdateContext) -> None:
        start = START.fullmatch(message.text or "")
        if start and ctx.customer is not None:
            try:
                await asyncio.to_thread(console.record_utm_start, ctx.customer.id, start[1])
            except Exception as error:  # noqa: BLE001 -- the start must answer anyway
                log.warning("operation=utm_start result=failed error_type=%s", type(error).__name__)
        raise SkipHandler()

    router.message.register(record, F.text.startswith("/start"))
    return router


def register(router: Router, console: Any) -> None:
    async def allowed(host: AdminHost, capability: str, *, keep_input: bool = False) -> bool:
        if not keep_input:
            host.ctx.conversation.finish()
        if await host.allowed(capability):
            return True
        await host.unavailable()
        return False

    async def listing(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host, READ):
            return
        page = action.data.get("page", 1)
        page = page if type(page) is int and 1 <= page <= 10_000 else 1
        result = await host.call("bot_utm_list", page=page, limit=8)
        body: list[Html] = []
        for item in result.get("items") or []:
            body += [
                esc(item.get("name")),
                field("Telegram", item.get("url") or "недоступна"),
                field("Сайт", item.get("website_url") or "недоступна"),
                Html(""),
            ]
        rows = []
        if await host.allowed(WRITE):
            rows.append([host.button("Создать ссылку", CREATE, icon="admin_promo_create")])
        rows += [
            [host.button(str(item["name"])[:60], STATS, icon="link", link=str(item["id"]))]
            for item in result.get("items") or []
        ]
        nav = []
        if page > 1:
            nav.append(host.button(texts.PREVIOUS, LIST, icon="prev", page=page - 1))
        if page * 8 < int(result.get("total", 0)):
            nav.append(host.button(texts.NEXT, LIST, icon="next", page=page + 1))
        await host.show("link", "UTM-ссылки", body or [esc("Ссылок пока нет.")], [*rows, nav])

    async def stats(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        link = action.data.get("link")
        if not await allowed(host, READ):
            return
        if not isinstance(link, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", link):
            await host.stale()
            return
        result = await host.call("bot_utm_stats", link)
        body = [
            field("Запусков", result.get("starts", 0)),
            field("Пользователей", result.get("unique_users", 0)),
            field("Оплаченных заказов", result.get("paid_orders", 0)),
        ]
        body += [
            field(
                "Поступления",
                money(row.get("amount", row.get("gross")), row.get("currency", "RUB")),
            )
            for row in result.get("gross") or []
        ]
        body += [
            field("Веб-переходов", result.get("website_visits", "недоступны")),
            field(
                "Уникальных посетителей сайта", result.get("website_unique_visitors", "недоступны")
            ),
            field(
                "Оплаченных заказов после веб-перехода",
                result.get("website_paid_orders", "недоступны"),
            ),
        ]
        await host.show("link", "Статистика ссылки", body, back=LIST)

    async def create(query: CallbackQuery, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host, WRITE):
            return
        ctx.conversation.expect(INPUT, values={})
        await host.show("link", "UTM-ссылки", [esc(STEPS[0][2])])

    async def on_text(message: Message, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        values = ctx.conversation.draft.get("values")
        if not await allowed(host, WRITE, keep_input=True):
            return
        values = dict(values) if isinstance(values, dict) else {}
        text = (message.text or "").strip()
        step = len(values)
        if step >= len(STEPS):
            ctx.conversation.finish()
            await host.stale()
            return
        if not 1 <= len(text) <= 100:
            await host.show(
                "error_heading", texts.CHECK_TITLE, [esc("Введите текст: от 1 до 100 символов.")]
            )
            return
        values[STEPS[step][0]] = text
        if step + 1 < len(STEPS):
            ctx.conversation.expect(INPUT, values=values)
            await host.show("link", "UTM-ссылки", [esc(STEPS[step + 1][2])])
            return
        ctx.conversation.finish()
        save = host.button(
            "Сохранить",
            SAVE,
            icon="save",
            style="success",
            values=values,
            key=secrets.token_urlsafe(16),
        )
        body = [field(label, values[key]) for key, label, _ in STEPS]
        await host.show("confirm_heading", "Проверьте изменение", body, [[save]], back=LIST)

    async def save(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        values, key = action.data.get("values"), action.data.get("key")
        if not await allowed(host, WRITE):
            return
        if not isinstance(values, dict) or set(values) != {k for k, _, _ in STEPS} or not key:
            await host.stale()
            return
        result = await host.call(
            "bot_utm_create",
            dict(values),
            texts.AUDIT_REASON,
            confirmed=True,
            request_key="telegram:" + key,
        )
        await host.show(
            "success_heading",
            "Ссылка создана",
            [esc(result.get("name")), field("Telegram", result.get("url") or "недоступна")],
            [[host.button("UTM-ссылки", LIST, icon="link")]],
            back=LIST,
        )

    callback = router.callback_query
    callback.register(listing, OnAction(LIST))
    callback.register(stats, OnAction(STATS))
    callback.register(create, OnAction(CREATE))
    callback.register(save, OnAction(SAVE))
    router.message.register(on_text, Expecting(INPUT), F.text, ~F.text.startswith("/"))
