"""The admin menu and its read-only sections (row 3.7, commit 8), from the shipap bot.

The sections, their capabilities and their texts are the shipap bot's `admin_flow.py`
(`AdminFlow.execute`, `statistics`, `action_capability`); the calendar is `calendar.py`. Each
handler is behind the router's `IsAdmin` root filter; it checks the capability of the section
to show the right screen, and the server checks it again on every call.

Owner questions Q3-Q5 of the design are open: `DECISIONS` holds the answers until then, in one
place.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urlsplit

from aiogram import Router
from aiogram.types import CallbackQuery

from vless_shopbot_core.conversations import Action, OnAction, OnStable
from vless_shopbot_core.middleware import UpdateContext
from vless_shopbot_core.models import Button
from vless_shopbot_core.telegram_content import safe_url

from . import calendar, texts
from .broadcasts import LIST as BROADCASTS
from .host import MENU, AdminHost
from .promos import PROMOS
from .render import Html, esc, field, money
from .tickets import LIST as TICKETS
from .users import USERS
from .utm import LIST as UTM

STABLE_MENU = "adm.menu"
STATS, PERIOD, CALENDAR, APPLY = "adm.stats", "adm.period", "adm.cal", "adm.cal.apply"
REFERRALS, PRODUCTS, SETTINGS, MESSAGES = (
    "adm.referrals",
    "adm.products",
    "adm.settings",
    "adm.msgs",
)


@dataclass(frozen=True)
class Decisions:
    """Answers to the owner questions of design 14 until the owner gives them: switch here.

    - Q4 a: «Настройки» is a link to the web `/settings` (the Telegram editor is outdated).
    - Q5 a: «Товары» is a read-only list with a link to the web `/tariffs`; False is Q5 c.
    - Q3 a: no «Резервные копии»: nothing runs the backup jobs in standalone (F4). There is no
      switch: Q3 b needs the backup jobs to run first, a separate row of the plan.
    """

    settings_link: bool = True
    products_list: bool = True


DECISIONS = Decisions()


@dataclass(frozen=True)
class Section:
    action: str
    title: str
    icon: str
    capability: str
    shown: Callable[[Decisions], bool] = lambda decisions: True


SECTIONS = (
    Section(STATS, "Статистика", "stats", "statistics_read"),
    Section(REFERRALS, "Топ рефералов", "referrals", "referrals_read"),
    Section(PRODUCTS, "Товары", "products", "catalog_read", lambda d: d.products_list),
    Section(BROADCASTS, "Рассылки", "messages", "broadcasts_write"),
    Section(PROMOS, "Промокоды", "admin_promos", "promos_write"),
    Section(TICKETS, "Обращения", "messages", "messages_write"),
    Section(USERS, "Пользователи", "users", "users_read"),
    Section(UTM, "UTM-ссылки", "link", "campaigns_read"),
    Section(SETTINGS, "Настройки", "settings", "settings_write", lambda d: d.settings_link),
    Section(MESSAGES, "Сообщения бота", "messages", "settings_write"),
)
"""The admin menu in the old order (`AdminFlow.execute`, action «admin»); later commits of
the row add users, broadcasts, promo codes and UTM links."""


def web_base(url: object) -> str | None:
    """The web panel's base URL for link buttons, or None when there is no safe one."""
    url = safe_url(url) if isinstance(url, str) else None
    return url.rstrip("/") if url and not urlsplit(url).query else None


def _pages(host: AdminHost, result: dict[str, Any], action: str, **data: Any) -> list[Button]:
    """«Предыдущая» and «Следующая» (`AdminFlow.pages`)."""
    page, total = int(result.get("page", 1)), int(result.get("total", 0))
    size = int(result.get("page_size", 10)) or 10
    row = []
    if page > 1:
        row.append(host.button(texts.PREVIOUS, action, icon="prev", **data, page=page - 1))
    if page * size < total:
        row.append(host.button(texts.NEXT, action, icon="next", **data, page=page + 1))
    return row


def _page(action: Action) -> int:
    page = action.data.get("page", 1)
    return page if type(page) is int and 1 <= page <= 10_000 else 1


def register(router: Router, console: Any, web: str | None, decisions: Decisions | None = None):
    """The menu and the sections of this commit on the admin router."""

    def chosen() -> Decisions:
        return decisions or DECISIONS

    async def allowed(host: AdminHost, capability: str) -> bool:
        host.ctx.conversation.finish()
        if await host.allowed(capability):
            return True
        await host.unavailable()
        return False

    async def menu(query: CallbackQuery, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        ctx.conversation.finish()
        capabilities = await host.capabilities()
        role = texts.ROLES.get(await host.role(), texts.ROLES["admin"])
        rows = [
            [host.button(section.title, section.action, icon=section.icon)]
            for section in SECTIONS
            if section.shown(chosen()) and section.capability in capabilities
        ]
        await host.show(
            "admin_heading",
            texts.ADMIN_TITLE,
            [esc(texts.brand_line(ctx.settings.brand.name)), field("Роль", role)],
            rows,
            back=None,
        )

    # Statistics and the calendar

    async def statistics(host: AdminHost, start: str, end: str) -> None:
        result = await host.call("bot_statistics", start_date=start, end_date=end)
        period = result.get("period") or {}
        first = date.fromisoformat(period.get("start_date") or start)
        last = date.fromisoformat(period.get("end_date") or end)
        body: list[Html] = [esc(f"{first:%d.%m.%Y} - {last:%d.%m.%Y} · МСК"), Html("")]
        for heading, key in (
            ("Сегодня", "today_money"),
            ("Выбранный период", "period_money"),
            ("За всё время", "all_time_money"),
        ):
            body.append(esc(heading))
            for row in result.get(key) or []:
                currency = row.get("currency", "RUB")
                body += [
                    field("Поступления", money(row.get("gross"), currency)),
                    field(
                        "После эквайринга (известные комиссии)",
                        money(row.get("actual_net"), currency),
                    ),
                    field("Комиссия неизвестна", row.get("unknown_fee_count", 0)),
                ]
                if row.get("estimated_count"):
                    body.append(
                        field("После эквайринга, оценка", money(row.get("estimated_net"), currency))
                    )
            if not result.get(key):
                body.append(esc("Нет платежей"))
            body.append(Html(""))
        body += [
            field("Покупок", result.get("purchase_count", 0)),
            field("Telegram-пользователей", result.get("telegram_users", 0)),
            field("Пользователей с автопродлением", result.get("recurring_users", 0)),
            Html(""),
            esc("Способы оплаты"),
        ]
        from shop_bot.integrations.payments import PROVIDERS

        methods = {name: module.LABEL for name, module in PROVIDERS.items()}
        for row in result.get("payment_methods") or []:
            name = methods.get(row.get("method"), row.get("method") or "Не определён")
            body.append(field(name, f"{row.get('count', 0)} · {row.get('percent', 0)}%"))
        body += [
            field("Не определён", result.get("unknown_method_count", 0)),
            Html(""),
            esc("Популярные тарифы"),
        ]
        for row in (result.get("popular_products") or [])[:10]:
            name = row.get("name") or row.get("product_id") or "Тариф"
            body.append(field(name, f"{row.get('count', 0)} · {row.get('percent', 0)}%"))
        rows = [
            [
                host.button("Сегодня", STATS, icon="today", period="today"),
                host.button("Всё время", STATS, icon="all", period="all"),
            ],
            [host.button("Указать свой период", PERIOD, icon="period")],
        ]
        if await host.allowed("referrals_read"):
            rows.append([host.button("Топ рефералов", REFERRALS, icon="referrals")])
        await host.show("stats_heading", "Статистика продаж", body, rows)

    def today(ctx: UpdateContext) -> str:
        return ctx.now().astimezone(calendar.MOSCOW).date().isoformat()

    async def stats(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host, "statistics_read"):
            return
        day = today(ctx)
        start = "1900-01-01" if action.data.get("period") == "all" else day
        await statistics(host, start, day)

    async def show_calendar(host: AdminHost, state: calendar.CalendarState) -> None:
        view = calendar.render_calendar(state)
        rows = [
            [
                host.button(
                    key.label,
                    CALENDAR,
                    icon=key.icon,
                    style="success" if key.selected else None,
                    state=calendar.state_data(state),
                    op=key.operation,
                    value=key.value,
                )
                for key in row
            ]
            for row in view.rows
        ]
        if view.complete:
            assert state.start is not None and state.end is not None
            rows.append(
                [
                    host.button(
                        "Применить период",
                        APPLY,
                        icon="apply",
                        style="success",
                        start=state.start.isoformat(),
                        end=state.end.isoformat(),
                    )
                ]
            )
        body = [esc(line) for line in view.body.split("\n")]
        await host.show("period_heading", "Укажите период", body, rows, back=STATS)

    async def period(query: CallbackQuery, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        if await allowed(host, "statistics_read"):
            await show_calendar(host, calendar.CalendarState.current(ctx.now()))

    async def calendar_step(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host, "statistics_read"):
            return
        try:
            state = calendar.state_from(action.data.get("state") or {})
            operation = action.data.get("op")
            if operation not in calendar.OPERATIONS:
                raise ValueError("unknown calendar operation")
            state = calendar.transition(state, operation, action.data.get("value"))
        except (ValueError, TypeError):
            await host.stale()
            return
        await show_calendar(host, state)

    async def apply(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host, "statistics_read"):
            return
        try:
            start = date.fromisoformat(str(action.data.get("start")))
            end = date.fromisoformat(str(action.data.get("end")))
            if end < start:
                raise ValueError("the period ends before it starts")
        except ValueError:
            await host.stale()
            return
        await statistics(host, start.isoformat(), end.isoformat())

    # Top referrers

    async def referrals(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host, "referrals_read"):
            return
        metric = "invited" if action.data.get("metric") == "invited" else "rewards"
        result = await host.call("bot_referrals", metric=metric, page=_page(action), limit=20)
        body = [
            esc(
                "Начисленные вознаграждения за вычетом отмен."
                if metric == "rewards"
                else "По числу приглашённых пользователей."
            )
        ]
        first = 1 + (int(result.get("page", 1)) - 1) * 20
        for index, item in enumerate(result.get("items") or [], start=first):
            name = str(item.get("telegram_id") or item.get("email") or item.get("account_id"))
            body.append(
                esc(
                    f"{index}. {name[:80]} · {money(item.get('rewards'))} · "
                    f"{item.get('invited_users', 0)} чел."
                )
            )
        rows = [
            [
                host.button(
                    "По вознаграждениям", REFERRALS, icon="referral_reward", metric="rewards"
                ),
                host.button("По приглашённым", REFERRALS, icon="referral_count", metric="invited"),
            ]
        ]
        pages = _pages(host, result, REFERRALS, metric=metric)
        await host.show("referrals_heading", "Топ-20 рефералов", body, [*rows, pages])

    # Links to the web panel: products (Q5), settings (Q4), the bot's messages

    def links(host: AdminHost, label: str, path: str) -> list[list[Button]]:
        return [[host.link(label, web + path)]] if web else []

    async def products(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not chosen().products_list or not await allowed(host, "catalog_read"):
            return
        result = await host.call("bot_products")
        items = list(result.get("items") or [])
        page, size = _page(action), 20
        body = [field("Товаров", result.get("total", len(items)))]
        for item in items[(page - 1) * size : page * size]:
            state = "" if item.get("available", True) else " · скрыт"
            price = money(item.get("price"), item.get("currency") or "RUB")
            body.append(esc(f"{item.get('name') or item.get('id')} · {price}{state}"))
        body.append(esc("Товары меняются в веб-панели, раздел «Тарифы»."))
        pages = _pages(host, {"page": page, "total": len(items), "page_size": size}, PRODUCTS)
        rows = [*links(host, "Открыть тарифы", "/tariffs"), pages]
        await host.show("products_heading", "Товары", body, rows)

    async def settings(query: CallbackQuery, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        if not chosen().settings_link or not await allowed(host, "settings_write"):
            return
        body = [esc("Настройки магазина и бота меняются в веб-панели.")]
        await host.show(
            "settings_heading", "Настройки", body, links(host, "Открыть настройки", "/settings")
        )

    async def messages(query: CallbackQuery, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host, "settings_write"):
            return
        body = [
            esc("Приветствие, экран согласия, FAQ и тексты поддержки настраиваются в веб-панели.")
        ]
        await host.show(
            "messages", "Сообщения бота", body, links(host, "Открыть сообщения", "/messages")
        )

    callback = router.callback_query
    callback.register(menu, OnAction(MENU))
    callback.register(menu, OnStable(STABLE_MENU))
    callback.register(stats, OnAction(STATS))
    callback.register(period, OnAction(PERIOD))
    callback.register(calendar_step, OnAction(CALENDAR))
    callback.register(apply, OnAction(APPLY))
    callback.register(referrals, OnAction(REFERRALS))
    callback.register(products, OnAction(PRODUCTS))
    callback.register(settings, OnAction(SETTINGS))
    callback.register(messages, OnAction(MESSAGES))
