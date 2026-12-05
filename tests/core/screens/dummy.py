"""A stand-in main menu used ONLY by the harness's own tests, never by the bot.

It draws the main menu of tests/snapshots/main_menu_trial.json from the shop's settings and
texts, so the example proves the runner, the seeding on both backends and the comparator end to
end. The real menu is row 3.2 (`vless_shopbot_core/bot/start.py`).
"""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from vless_shopbot_core.bot import OnAction, ScreenDeps, UpdateContext


def menu_screen(ctx: UpdateContext, *, order=None, style="primary", title=None):
    """Text and buttons of the menu; the keyword arguments break it on purpose in tests."""
    title = title or "🌐 " + ctx.texts("menu_title")
    text = f"<b>{title}</b>\n\n{ctx.texts('welcome')}"
    button = ctx.button
    rows = [[button("🛍 Каталог", "catalog", style=style, intent="purchase")]]
    subscriptions = button("🗂 Подписки", "subscriptions")
    if ctx.settings.trial.days > 0:
        trial = button("🛍 " + ctx.texts("button_trial"), "trial", style="primary")
        rows.append([trial, subscriptions])
    else:
        rows.append([subscriptions])
    rows += [
        [button("👤 Профиль", "profile"), button("🎁 Бонусы", "bonuses")],
        [button("🏷 Промокод", "promo"), button("💬 FAQ", "help")],
    ]
    return text, [rows[i] for i in order] if order else rows


def register(router: Router, deps: ScreenDeps, **breakage) -> None:
    """`/start` and the «Каталог» button; `breakage` goes to `menu_screen`."""

    @router.message(Command("start"))
    async def start(message: Message, ctx: UpdateContext) -> None:
        ctx.conversation.clear()
        await ctx.send(*menu_screen(ctx, **breakage))

    @router.callback_query(OnAction("catalog"))
    async def catalog(query: CallbackQuery, ctx: UpdateContext) -> None:
        await ctx.show("Каталог", [[ctx.link_button("Сайт", "https://vpn.example/")]])


def broken(**breakage):
    """`register` of a menu broken as `menu_screen` describes."""

    def register_broken(router: Router, deps: ScreenDeps) -> None:
        register(router, deps, **breakage)

    return register_broken
