"""Row 3.8, commit 4a: rules of the old bot's tests on the core `ShopApp` (memory ports).

Link previews, stable callback parsing, the membership gate around a failing screen, the brand
and owner texts read per update, and the main menu without a brand.
"""

from __future__ import annotations

import asyncio

import pytest
from aiogram.filters import Command
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Message

from vless_shopbot_core.bot import default_screens, start
from vless_shopbot_core.conversations import OnAction, parse_stable
from vless_shopbot_core.errors import TemporaryFailure

from .test_app import Shop, message, press
from .test_start import CHANNEL, World

# --- link previews (old test_presentation: presenter disables previews) ------------------------


def previews(router, deps):
    @router.message(Command("start"))
    async def start_(message: Message, ctx):
        await ctx.send("https://example.test/a", [[ctx.button("Дальше", "next")]])

    @router.callback_query(OnAction("next"))
    async def next_(query: CallbackQuery, ctx):
        await ctx.show("https://example.test/b")

    @router.message(Command("preview"))
    async def wanted(message: Message, ctx):
        await ctx.send("https://example.test/c", preview=True)


async def test_screens_send_and_edit_without_link_previews():
    shop = Shop(screens=[previews])
    await shop.feed(message("/start"))
    callback = shop.bot().session.sent()[-1].reply_markup.inline_keyboard[0][0].callback_data
    await shop.feed(press(callback))
    await shop.feed(message("/preview"))
    sent, edited, wanted = shop.bot().session.sent()
    assert isinstance(sent, SendMessage) and isinstance(edited, EditMessageText)
    assert sent.link_preview_options.is_disabled is True
    assert edited.link_preview_options.is_disabled is True
    # A screen that wants the preview asks for it explicitly.
    assert wanted.link_preview_options.is_disabled is False


# --- stable buttons of old reminders (old test_shipap_renewal_reminders_bot) -------------------


def test_old_renew_button_takes_only_a_clean_id():
    action = parse_stable("notice:renew:sub-1_A")
    assert action is not None and action.stable
    assert (action.name, dict(action.data)) == ("renew", {"id": "sub-1_A"})
    assert parse_stable("notice:renew:" + "x" * 50).data["id"] == "x" * 50
    for bad in (
        "notice:renew:",
        "notice:renew:sub 1",
        "notice:renew:sub:1",
        "notice:renew:" + "x" * 51,
        "notice:renew:sub1\n",
        "notice:renew:sub1 ",
    ):
        assert parse_stable(bad) is None, bad
    # The same rules for the new stable buttons.
    assert parse_stable("a:renew:sub-1").data["id"] == "sub-1"
    for bad in ("a:renew:", "a:renew:sub 1", "a:renew:a:b", "a:renew:sub1\n", "a:Renew:sub1"):
        assert parse_stable(bad) is None, bad


# --- the channel gate does not swallow a screen's error (old test_membership_gate) ------------


def failing_after_the_check(error):
    def register(router, deps):
        @router.message(Command("boom"))
        async def boom(message: Message, ctx):
            raise error

    return register


async def test_an_error_of_a_screen_after_a_passed_check_is_not_a_channel_screen():
    error = PermissionError("a later Telegram call was refused")
    world = World(settings=CHANNEL, screens=[start.register, failing_after_the_check(error)])
    await world.send("/start")  # a member: the main menu
    world.session.calls.clear()
    await world.send("/boom")
    [check, screen] = world.session.calls
    assert type(check).__name__ == "GetChatMember"
    assert screen.text.startswith("<b>Действие не выполнено</b>")
    assert "канал" not in screen.text.casefold()
    assert screen.reply_markup is None  # no «Я подписался»
    [alert] = world.state.sent
    assert alert.text == "operations_attention"


async def test_a_temporary_failure_after_a_passed_check_reaches_the_webhook():
    world = World(
        settings=CHANNEL,
        screens=[start.register, failing_after_the_check(TemporaryFailure("database is away"))],
    )
    await world.send("/start")
    world.session.calls.clear()
    with pytest.raises(TemporaryFailure):
        await world.send("/boom")
    assert [type(c).__name__ for c in world.session.calls] == ["GetChatMember"]


# --- brand and owner texts are read on every update (old test_instance_brand, shared_backend) --


def brand_shop():
    shop = Shop(shops=2, screens=[start.register])
    for scope, name in zip(shop.scopes, ("Первый VPN", "Второй VPN"), strict=True):
        shop.platform.store_raw(scope, "brand.name", name)
    return shop


async def test_two_bots_of_one_app_show_their_own_brand_at_the_same_time():
    shop = brand_shop()
    own = ("Первый VPN", "Второй VPN")
    for _ in range(2):
        await asyncio.gather(shop.feed(message("/start"), 0), shop.feed(message("/start"), 1))
        for index in (0, 1):
            text = shop.bot(index).session.sent()[-1].text
            assert own[index] in text and own[1 - index] not in text
        # The second round shows the menus, after both customers accept the documents.
        for scope in shop.scopes:
            state = shop.platform.state(scope)
            await shop.platform.accept_terms(scope, state.by_tg[501], state.legal)
    for index in (0, 1):
        assert shop.bot(index).session.sent()[-1].text.startswith(f"<b>🌐 Меню {own[index]}</b>")
    # A late rename of one bot reaches only that bot, on its next update.
    shop.platform.store_raw(shop.scopes[0], "brand.name", "Поздняя подмена")
    await asyncio.gather(shop.feed(message("/start"), 0), shop.feed(message("/start"), 1))
    assert "Поздняя подмена" in shop.bot(0).session.sent()[-1].text
    assert "Поздняя подмена" not in shop.bot(1).session.sent()[-1].text


async def test_owner_edited_menu_text_shows_on_the_next_start_without_restart():
    world = World()
    world.platform.store_raw(world.scope, "texts.overrides", {"welcome": "Первое меню"})
    await world.send("/start")
    assert "Первое меню" in world.session.last().text
    assert world.session.find("Каталог")
    world.platform.store_raw(world.scope, "texts.overrides", {"welcome": "Обновлённое меню"})
    await world.send("/start")
    text = world.session.last().text
    assert "Обновлённое меню" in text and "Первое меню" not in text


async def test_without_a_brand_the_menu_works_and_nothing_is_sold():
    world = World(screens=default_screens())
    world.platform.store_raw(world.scope, "brand.name", "")
    await world.send("/start")
    menu = world.session.last()
    assert menu.text.startswith("<b>🌐 Меню")
    assert "{brand}" not in menu.text and "None" not in menu.text
    buttons = [b for row in menu.reply_markup.inline_keyboard for b in row]
    assert buttons and all(b.callback_data for b in buttons)
    assert all(b.icon_custom_emoji_id is None for b in buttons)
    # The storefront refuses sales without a brand (`no_brand`): the catalog has no tariffs.
    await world.press("Каталог")
    catalog = world.session.last()
    assert "Нет доступных тарифов" in catalog.text
    labels = [b.text for row in catalog.reply_markup.inline_keyboard for b in row]
    assert all("₽" not in label for label in labels)
