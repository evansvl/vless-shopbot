"""Row 3.2 on the memory ports: start, consent, channel, ban, trial button, main menu registry."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from itertools import count
from zoneinfo import ZoneInfo

import pytest
from aiogram import Bot, Router
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageText,
    GetChatMember,
    SendMessage,
)
from aiogram.types import ChatMemberLeft, ChatMemberMember, Message, User

from vless_shopbot_core.app import ShopApp, ShopContext, StaticResolver
from vless_shopbot_core.bot import ScreenDeps, start
from vless_shopbot_core.bot.menu import MainMenu, MenuEntry, MenuFacts
from vless_shopbot_core.models import Subscription
from vless_shopbot_core.testing import data
from vless_shopbot_core.testing.fakes import MemoryPlatform

DATE = 1791384304
UID = 501
CHANNEL = {"channel.url": "https://t.me/example_vpn", "channel.required": True}
_ids = count(1)


class Session(BaseSession):
    """Answers Bot API calls without the network; `getChatMember` from `member`."""

    def __init__(self):
        super().__init__()
        self.calls = []
        self.member = "member"  # "member", "left" or an exception to raise

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):  # pragma: no cover
        if False:
            yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, GetChatMember):
            if isinstance(self.member, Exception):
                raise self.member
            user = User(id=method.user_id, is_bot=False, first_name="Пример")
            if self.member == "member":
                return ChatMemberMember(user=user)
            return ChatMemberLeft(user=user)
        if isinstance(method, AnswerCallbackQuery):
            return True
        return Message.model_validate(
            {
                "message_id": 100 + len(self.calls),
                "date": DATE,
                "chat": {"id": method.chat_id or UID, "type": "private"},
                "text": getattr(method, "text", ""),
            },
            context={"bot": bot},
        )

    def screens(self):
        return [c for c in self.calls if isinstance(c, (SendMessage, EditMessageText))]

    def last(self):
        return self.screens()[-1]

    def labels(self):
        markup = self.last().reply_markup
        return [[b.text for b in row] for row in markup.inline_keyboard] if markup else []

    def find(self, label):
        for call in reversed(self.screens()):
            for row in call.reply_markup.inline_keyboard if call.reply_markup else ():
                for button in row:
                    if label in button.text:
                        return button
        raise AssertionError(f"no button {label!r}")

    def answers(self):
        return [c for c in self.calls if isinstance(c, AnswerCallbackQuery)]


class World:
    def __init__(self, *, settings=None, screens=None, accepted=True, legal=True, **options):
        self.platform = MemoryPlatform(settings=settings)
        self.scope = self.platform.add_shop()
        if not legal:
            self.platform.state(self.scope).legal = None
        self.session = Session()
        self.bot = Bot(f"{self.scope.tg_bot_id}:example-token", session=self.session)
        shop = ShopContext(self.scope, self.platform.backends(self.scope))
        self.app = ShopApp(
            StaticResolver({self.scope.tg_bot_id: shop}),
            storage=MemoryStorage(),
            screens=screens or [start.register],
            strict=True,
            **options,
        )
        self.accepted = accepted

    @property
    def state(self):
        return self.platform.state(self.scope)

    def customer(self):
        return self.state.customers[self.state.by_tg[UID]]

    async def send(self, text):
        update = {
            "update_id": next(_ids),
            "message": {
                "message_id": next(_ids),
                "date": DATE,
                "chat": {"id": UID, "type": "private"},
                "from": {"id": UID, "is_bot": False, "first_name": "Пример"},
                "text": text,
            },
        }
        await self.app.feed(self.bot, update)
        if self.accepted and self.state.legal is not None:
            # The customer exists now: accept once, so later screens skip the consent step.
            self.accepted = False
            customer = self.customer()
            await self.platform.accept_terms(self.scope, customer.id, self.state.legal)
            self.session.calls.clear()
            await self.app.feed(self.bot, {**update, "update_id": next(_ids)})
        return update

    async def press(self, label=None, *, data=None, update_id=None):
        if data is None:
            data = self.session.find(label).callback_data
        update = {
            "update_id": update_id or next(_ids),
            "callback_query": {
                "id": f"cb{next(_ids)}",
                "from": {"id": UID, "is_bot": False, "first_name": "Пример"},
                "chat_instance": "ci",
                "data": data,
                "message": {
                    "message_id": 7,
                    "date": DATE,
                    "chat": {"id": UID, "type": "private"},
                    "text": "меню",
                },
            },
        }
        await self.app.feed(self.bot, update)
        return update


MENU_TITLE = f"<b>🌐 Меню {data.BRAND}</b>"


# Start and consent


async def test_start_without_consent_shows_documents_and_accepting_opens_the_menu():
    world = World(accepted=False)
    await world.send("/start")
    screen = world.session.last()
    assert "Добро пожаловать" in screen.text and "«Принимаю условия»" in screen.text
    assert world.session.labels() == [
        ["🔒 Политика конфиденциальности"],
        ["📄 Пользовательское соглашение"],
        ["✅ Принимаю условия"],
    ]
    assert world.session.find("Политика").url == world.state.legal.policy.url
    assert world.session.find("Принимаю").style == "success"

    await world.press("Принимаю условия")

    customer = world.customer()
    assert customer.accepted_terms.id == world.state.legal.terms.id
    assert customer.accepted_policy.id == world.state.legal.policy.id
    assert isinstance(world.session.last(), EditMessageText)
    assert world.session.last().text.startswith(MENU_TITLE)


async def test_documents_changed_after_the_screen_show_the_new_ones():
    world = World(accepted=False)
    await world.send("/start")
    button = world.session.find("Принимаю условия")
    world.state.legal = data.legal_set(version=2)

    await world.press(data=button.callback_data)

    assert world.customer().accepted_terms is None
    assert world.session.find("Пользовательское соглашение").url.endswith("/terms/v2")


async def test_shop_without_documents_shows_the_menu_without_consent():
    world = World(accepted=False, legal=False)
    await world.send("/start")
    assert world.session.last().text.startswith(MENU_TITLE)


async def test_main_menu_rows_follow_the_current_bot():
    world = World()
    await world.send("/start")
    assert world.session.labels() == [
        ["🛍 Каталог"],
        ["🛍 Пробный период", "🗂 Мои подписки (0)"],
        ["👤 Профиль", "🎁 Бонусы"],
        ["🏷 Промокод", "💬 FAQ"],
        ["📄 Документы"],
    ]
    assert world.session.find("Каталог").style == "primary"
    assert world.session.find("Пробный период").style == "primary"


async def test_promo_is_hidden_without_the_capability():
    world = World()
    world.platform._capabilities = frozenset({"bonuses"})
    world.app = ShopApp(
        StaticResolver(
            {world.scope.tg_bot_id: ShopContext(world.scope, world.platform.backends(world.scope))}
        ),
        storage=MemoryStorage(),
        screens=[start.register],
        strict=True,
    )
    await world.send("/start")
    labels = sum(world.session.labels(), [])
    assert "🏷 Промокод" not in labels and "🎁 Бонусы" in labels


async def test_main_button_and_old_notice_open_the_menu():
    world = World()
    await world.send("/start")
    await world.press("FAQ")  # no module takes «FAQ» here: the menu again
    await world.press(data="notice:main")
    await world.press(data="a:main")
    menus = [c for c in world.session.screens() if c.text.startswith(MENU_TITLE)]
    assert len(menus) == 4


async def test_unknown_button_and_any_message_open_the_menu_in_place():
    world = World()
    await world.send("/start")
    world.session.calls.clear()
    await world.press(data="s:expired")
    assert isinstance(world.session.calls[0], AnswerCallbackQuery)
    assert isinstance(world.session.calls[1], EditMessageText)
    assert world.session.calls[1].text.startswith(MENU_TITLE)
    await world.send("привет")
    assert isinstance(world.session.last(), SendMessage)
    assert world.session.last().text.startswith(MENU_TITLE)


# Ban


async def test_banned_customer_gets_the_ban_screen_only():
    world = World()
    await world.send("/start")
    customer = world.customer()
    world.state.customers[customer.id] = replace(customer, banned_at=world.platform.now())
    world.session.calls.clear()

    await world.send("/start")
    await world.press(data="a:main")

    texts = [c.text for c in world.session.screens()]
    assert texts == ["Вы заблокированы и не можете использовать этого бота."] * 2
    assert len(world.session.answers()) == 1


async def test_on_banned_of_the_app_wins_over_the_ban_screen():
    seen = []

    async def on_banned(ctx):
        seen.append(ctx.customer.id)

    world = World(on_banned=on_banned)
    await world.send("/start")
    customer = world.customer()
    world.state.customers[customer.id] = replace(customer, banned_at=world.platform.now())
    world.session.calls.clear()
    await world.send("/start")
    assert seen == [customer.id] and world.session.screens() == []


# Channel


async def test_customer_outside_the_channel_gets_the_channel_screen():
    world = World(settings=CHANNEL)
    world.session.member = "left"
    await world.send("/start")
    screen = world.session.last()
    assert screen.text.startswith("<b>📢 Подписка на канал</b>")
    assert world.session.labels() == [["📢 Перейти в канал"], ["✅ Я подписался"]]
    assert world.session.find("Перейти").url.startswith("https://t.me/example_vpn")
    check = next(c for c in world.session.calls if isinstance(c, GetChatMember))
    assert check.chat_id == "@example_vpn" and check.user_id == UID


async def test_joined_button_alerts_until_the_customer_joins():
    world = World(settings=CHANNEL)
    world.session.member = "left"
    await world.send("/start")
    await world.press("Я подписался")
    [answer] = world.session.answers()
    assert answer.show_alert and "пока не видна" in answer.text

    world.session.member = "member"
    await world.press("Я подписался")
    assert world.session.last().text.startswith(MENU_TITLE)


async def test_member_reaches_the_menu_and_no_check_without_the_setting():
    world = World(settings=CHANNEL)
    await world.send("/start")
    assert world.session.last().text.startswith(MENU_TITLE)

    plain = World()
    await plain.send("/start")
    assert not any(isinstance(c, GetChatMember) for c in plain.session.calls)


async def test_failed_check_shows_its_screen_and_a_network_error_escapes():
    world = World(settings=CHANNEL)
    world.session.member = TelegramBadRequest(GetChatMember(chat_id="@x", user_id=1), "no rights")
    await world.send("/start")
    assert "Не удалось проверить подписку" in world.session.last().text

    world.session.member = TelegramNetworkError(GetChatMember(chat_id="@x", user_id=1), "down")
    with pytest.raises(TelegramNetworkError):
        await world.send("/start")


async def test_a_check_the_session_guard_refuses_shows_the_failed_check_screen():
    """A standalone `GuardedSession` refuses with `PermissionError`, not a Telegram error (3.7)."""
    world = World(settings=CHANNEL)
    world.session.member = PermissionError("Channel membership check is outside the channel")
    await world.send("/start")
    assert "Не удалось проверить подписку" in world.session.last().text


# Trial


def _trial_view(seen):
    def register(router: Router, deps: ScreenDeps) -> None:
        async def show(ctx, subscription):
            seen.append(subscription)
            await ctx.show(f"Подписка {subscription.id}")

        deps.views["subscription"] = show

    return register


async def test_trial_button_starts_the_trial_once_and_opens_the_subscription():
    seen = []
    world = World(screens=[start.register, _trial_view(seen)])
    await world.send("/start")
    data_ = world.session.find("Пробный период").callback_data
    update = await world.press(data=data_)
    # The same update again (Telegram repeats it after a 500): the same subscription, no second.
    await world.press(data=data_, update_id=update["update_id"])

    assert len(seen) == 2 and seen[0].id == seen[1].id and seen[0].is_trial
    owned = [s for owner, s in world.state.subscriptions.values() if owner == world.customer().id]
    assert len(owned) == 1


async def test_trial_without_the_subscription_screen_shows_the_menu():
    world = World()
    await world.send("/start")
    await world.press("Пробный период")
    assert world.session.last().text.startswith(MENU_TITLE)
    assert "🛍 Пробный период" not in sum(world.session.labels(), [])
    assert "🗂 Мои подписки (1)" in sum(world.session.labels(), [])


async def test_trial_asks_for_consent_first():
    world = World(screens=[start.register, _trial_view([])])
    await world.send("/start")
    button = world.session.find("Пробный период")
    world.state.legal = data.legal_set(version=2)
    world.state.legal = replace(
        world.state.legal,
        terms=replace(world.state.legal.terms, conditions_hash="changed"),
    )
    await world.press(data=button.callback_data)
    assert world.session.find("Принимаю условия")
    assert world.state.subscriptions == {}


# Menu registry


def _facts():
    return MenuFacts(capabilities=frozenset(), subscriptions=(), trial=None)


def test_default_entries_yield_to_the_owner_and_owners_do_not_collide():
    def button(text):
        return lambda ctx, facts: text

    menu = MainMenu()
    menu.add(MenuEntry("profile", 40, button("default")), default=True)
    menu.add(MenuEntry("profile", 40, button("owner")))
    menu.add(MenuEntry("profile", 40, button("late default")), default=True)
    assert [e.button(None, _facts()) for e in menu] == ["owner"]
    with pytest.raises(ValueError):
        menu.add(MenuEntry("profile", 41, button("second owner")))
    menu.add(MenuEntry("profile", 41, button("replaced")), replace=True)
    assert [e.button(None, _facts()) for e in menu] == ["replaced"]


def test_rows_put_the_first_button_alone_and_pair_the_rest():
    menu = MainMenu()
    for key, order in (("d", 40), ("a", 10), ("hidden", 15), ("b", 20), ("c", 30)):
        menu.add(MenuEntry(key, order, lambda ctx, facts, k=key: None if k == "hidden" else k))
    assert menu.rows(None, _facts()) == [["a"], ["b", "c"], ["d"]]


async def test_an_entry_of_another_module_shows_in_the_menu():
    def register(router: Router, deps: ScreenDeps) -> None:
        deps.menu.add(MenuEntry("extra", 95, lambda ctx, facts: ctx.button("Ещё раздел", "extra")))

    world = World(screens=[start.register, register])
    await world.send("/start")
    assert world.session.labels()[-1] == ["📄 Документы", "Ещё раздел"]


# Row 3.12: «Документы» and the end of the subscription in the menu


async def test_documents_open_terms_policy_and_refund():
    world = World()
    await world.send("/start")
    await world.press("Документы")
    legal = world.state.legal
    screen = world.session.last()
    assert screen.text.startswith("<b>📄 Документы</b>\n\n")
    assert world.session.labels() == [
        ["📄 Пользовательское соглашение"],
        ["🔒 Политика конфиденциальности"],
        ["↩️ Возвраты"],
        ["⬅️ Назад", "🏠 Главное меню"],
    ]
    assert world.session.find("Пользовательское").url == legal.terms.url
    assert world.session.find("Политика").url == legal.policy.url
    assert world.session.find("Возвраты").url == legal.terms.url + "#refund"
    assert world.session.find("Назад").style == "danger"
    await world.press("Главное меню")
    assert world.session.last().text.startswith(MENU_TITLE)


async def test_documents_without_published_documents_say_so():
    world = World(legal=False)
    await world.send("/start")
    await world.press("Документы")
    assert "Документы пока не опубликованы." in world.session.last().text
    assert world.session.labels() == [["⬅️ Назад", "🏠 Главное меню"]]


def _subscribe(world, sid, days, *, status="active"):
    now = world.platform.now()
    world.state.subscriptions[sid] = (
        world.customer().id,
        Subscription(
            id=sid,
            seq=len(world.state.subscriptions) + 1,
            status=status,
            is_trial=False,
            started_at=now,
            expires_at=now + timedelta(days=days),
        ),
    )


async def _menu_text(world):
    await world.press(data="a:main")
    return world.session.last().text


async def test_menu_names_the_end_of_the_only_subscription():
    world = World()
    await world.send("/start")
    assert "действует до" not in world.session.last().text
    _subscribe(world, "s1", 10)
    expected = (world.platform.now() + timedelta(days=10)).astimezone(ZoneInfo("Europe/Moscow"))
    text = await _menu_text(world)
    assert text.endswith(f"\n\nПодписка действует до {expected:%d.%m.%Y %H:%M} МСК.")


async def test_menu_names_the_nearest_end_and_how_many_more():
    world = World()
    await world.send("/start")
    _subscribe(world, "s1", 40)
    _subscribe(world, "s2", 5)
    _subscribe(world, "s3", 90)
    _subscribe(world, "old", -3, status="expired")
    nearest = (world.platform.now() + timedelta(days=5)).astimezone(ZoneInfo("Europe/Moscow"))
    text = await _menu_text(world)
    assert text.endswith(
        f"Ближайшая подписка действует до {nearest:%d.%m.%Y %H:%M} МСК. Ещё подписок: 2."
    )
    assert "🗂 Мои подписки (4)" in sum(world.session.labels(), [])


async def test_menu_without_expiry_when_the_setting_is_off():
    world = World(settings={"menu.show_expiry": False})
    await world.send("/start")
    _subscribe(world, "s1", 10)
    assert "действует до" not in await _menu_text(world)


async def test_menu_date_follows_the_time_zone_setting():
    world = World(settings={"appearance.timezone": "Asia/Yekaterinburg"})
    await world.send("/start")
    _subscribe(world, "s1", 10)
    local = (world.platform.now() + timedelta(days=10)).astimezone(ZoneInfo("Asia/Yekaterinburg"))
    assert f"{local:%d.%m.%Y %H:%M} +05." in await _menu_text(world)
