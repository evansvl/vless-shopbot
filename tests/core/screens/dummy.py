"""A stand-in main menu used ONLY by the harness's own tests, never by the bot.

It draws the main menu of tests/snapshots/main_menu_trial.json (the core's menu of a customer
with two subscriptions, since row 3.8) from the shop's settings, texts and subscriptions, so the example proves the runner, the seeding on both backends and the comparator end to
end. The real menu is row 3.2 (`vless_shopbot_core/bot/start.py`).
"""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from vless_shopbot_core.bot import OnAction, ScreenDeps, UpdateContext
from vless_shopbot_core.bot.ui import days_left, moment


def menu_screen(
    ctx: UpdateContext, status: str, count: int, *, order=None, style="primary", title=None
):
    """Text and buttons of the menu; the keyword arguments break it on purpose in tests."""
    title = title or "🌐 " + ctx.texts("menu_title")
    text = f"<b>{title}</b>\n\n{ctx.texts('welcome')}\n\n{status}"
    button = ctx.button
    rows = [
        [button("🛍 Каталог", "catalog", style=style, intent="purchase")],
        [button(f"🗂 Мои подписки ({count})", "subscriptions"), button("👤 Профиль", "profile")],
        [button("🎁 Бонусы", "bonuses"), button("🏷 Промокод", "promo")],
        [button("💬 FAQ", "help"), button("📄 Документы", "documents")],
        [button("💬 Поддержка", "support")],
    ]
    return text, [rows[i] for i in order] if order else rows


async def status(ctx: UpdateContext) -> tuple[str, int]:
    """The nearest subscription's end and how many more there are, and their number."""
    assert ctx.customer is not None
    subscriptions = await ctx.backends.subscriptions.list(ctx.scope, ctx.customer.id)
    nearest = min(subscriptions, key=lambda sub: sub.expires_at)
    line = ctx.texts(
        "menu_expiry_more",
        expires_at=moment(ctx, nearest.expires_at),
        days_left=days_left(ctx.now(), nearest.expires_at),
        n=len(subscriptions) - 1,
    )
    return line, len(subscriptions)


def register(router: Router, deps: ScreenDeps, **breakage) -> None:
    """`/start` and the «Каталог» button; `breakage` goes to `menu_screen`."""

    @router.message(Command("start"))
    async def start(message: Message, ctx: UpdateContext) -> None:
        ctx.conversation.clear()
        await ctx.send(*menu_screen(ctx, *await status(ctx), **breakage))

    @router.callback_query(OnAction("catalog"))
    async def catalog(query: CallbackQuery, ctx: UpdateContext) -> None:
        await ctx.show("Каталог", [[ctx.link_button("Сайт", "https://vpn.example/")]])


def broken(**breakage):
    """`register` of a menu broken as `menu_screen` describes."""

    def register_broken(router: Router, deps: ScreenDeps) -> None:
        register(router, deps, **breakage)

    return register_broken
