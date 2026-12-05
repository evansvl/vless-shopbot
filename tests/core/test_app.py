"""`ShopApp` on the memory ports: real `Update` objects, a fake Telegram session (plan 7.1, row 3.1)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from itertools import count

import pytest
from aiogram import Bot, F, Router
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.filters import Command
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import (
    AnswerCallbackQuery,
    AnswerPreCheckoutQuery,
    EditMessageText,
    SendMessage,
)
from aiogram.types import CallbackQuery, Message

from vless_shopbot_core.app import ShopApp, ShopContext, StaticResolver
from vless_shopbot_core.bot import ScreenDeps
from vless_shopbot_core.conversations import Expecting, OnAction, OnStable, stable_callback
from vless_shopbot_core.errors import NotFound, TemporaryFailure
from vless_shopbot_core.middleware import ContextMisuse
from vless_shopbot_core.testing import data
from vless_shopbot_core.testing.fakes import MemoryPlatform

DATE = 1791384304
_ids = count(1)


class FakeSession(BaseSession):
    """Records Bot API calls and answers them without the network."""

    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        if False:
            yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, (AnswerCallbackQuery, AnswerPreCheckoutQuery)):
            return True
        return Message.model_validate(
            {
                "message_id": 100 + len(self.calls),
                "date": DATE,
                "chat": {"id": method.chat_id, "type": "private"},
                "text": getattr(method, "text", ""),
            },
            context={"bot": bot},
        )

    def sent(self):
        return [call for call in self.calls if isinstance(call, (SendMessage, EditMessageText))]


def user(uid=501):
    return {"id": uid, "is_bot": False, "first_name": "Пример", "username": f"user{uid}"}


def message(text, uid=501, chat_type="private"):
    return {
        "update_id": next(_ids),
        "message": {
            "message_id": next(_ids),
            "date": DATE,
            "chat": {"id": uid if chat_type == "private" else -100500, "type": chat_type},
            "from": user(uid),
            "text": text,
        },
    }


def press(callback_data, uid=501):
    return {
        "update_id": next(_ids),
        "callback_query": {
            "id": f"cb{next(_ids)}",
            "from": user(uid),
            "chat_instance": "ci",
            "data": callback_data,
            "message": {
                "message_id": 7,
                "date": DATE,
                "chat": {"id": uid, "type": "private"},
                "text": "меню",
            },
        },
    }


class Shop:
    """A memory platform with shops, one bot per shop and an app over all of them."""

    def __init__(self, shops=1, screens=(), platform=None, **app_options):
        self.platform = platform or MemoryPlatform()
        self.scopes = [self.platform.add_shop() for _ in range(shops)]
        self.bots = {}
        resolved = {}
        for scope in self.scopes:
            bot = Bot(f"{scope.tg_bot_id}:example-token", session=FakeSession())
            self.bots[scope.bot_id] = bot
            resolved[scope.tg_bot_id] = ShopContext(scope, self.platform.backends(scope))
        self.app = ShopApp(
            StaticResolver(resolved),
            storage=MemoryStorage(),
            screens=screens,
            **{"strict": True, **app_options},
        )

    def bot(self, index=0):
        return self.bots[self.scopes[index].bot_id]

    async def feed(self, update, index=0):
        return await self.app.feed(self.bot(index), update)


class Recorder:
    """A dummy screen: answers /start and keeps the context of each update."""

    def __init__(self):
        self.seen = []

    def register(self, router: Router, deps: ScreenDeps) -> None:
        self.deps = deps
        router.message.register(self.start, Command("start"))

    async def start(self, message: Message, ctx):
        self.seen.append(ctx)
        await ctx.send(ctx.texts("error_title"))


async def test_update_reaches_a_registered_screen_with_its_context():
    platform = MemoryPlatform(settings={"texts.overrides": {"error_title": "Свой заголовок"}})
    screen = Recorder()
    shop = Shop(screens=[screen.register], platform=platform)
    update = message("/start ref_abc")

    await shop.feed(update)

    [ctx] = screen.seen
    scope = shop.scopes[0]
    assert ctx.scope == scope
    assert ctx.backends.customers is platform
    assert ctx.settings.brand.name == data.settings().brand.name
    assert ctx.loaded.warnings == ()
    assert ctx.customer.tg_user_id == 501
    assert platform.state(scope).by_tg[501] == ctx.customer.id
    assert ctx.user.username == "user501"
    assert ctx.chat_id == 501
    assert ctx.now() == platform.now()
    assert ctx.request_key() == f"tg:{scope.bot_id}:{update['update_id']}"
    assert screen.deps.menu_ttl == 900
    [sent] = shop.bot().session.sent()
    assert sent.text == "Свой заголовок"
    assert sent.parse_mode == "HTML"


async def test_request_key_steps():
    screen = Recorder()
    shop = Shop(screens=[screen.register])
    update = message("/start")
    await shop.feed(update)
    ctx = screen.seen[0]
    base = f"tg:{shop.scopes[0].bot_id}:{update['update_id']}"
    assert ctx.request_key("ready") == base + ":ready"
    assert ctx.request_key("owner") == base + ":owner"
    with pytest.raises(ValueError):
        ctx.request_key("Bad step")
    with pytest.raises(ValueError):
        ctx.request_key("a:b")


async def test_two_bots_keep_customers_and_menus_apart():
    tokens = {}

    def register(router, deps):
        @router.message(Command("start"))
        async def start(message: Message, ctx):
            tokens[ctx.scope.bot_id] = (ctx.customer.id, ctx.button("Дальше", "next").callback_data)
            await ctx.send("меню", [[ctx.button("Дальше", "next")]])

        @router.callback_query(OnAction("next"))
        async def next_(query: CallbackQuery, ctx):
            await ctx.show(f"дальше {ctx.scope.bot_id}")

    shop = Shop(shops=2, screens=[register])
    await shop.feed(message("/start"), 0)
    await shop.feed(message("/start"), 1)
    first, second = (shop.scopes[0].bot_id, shop.scopes[1].bot_id)
    assert tokens[first][0] != tokens[second][0]
    for scope in shop.scopes:
        assert len(shop.platform.state(scope).customers) == 1

    # The menu of bot A is unknown in bot B: B shows the stale screen, A goes on.
    await shop.feed(press(tokens[first][1]), 1)
    stale = shop.bot(1).session.sent()[-1]
    assert isinstance(stale, SendMessage)
    assert "Меню устарело" in stale.text
    await shop.feed(press(tokens[first][1]), 0)
    shown = shop.bot(0).session.sent()[-1]
    assert isinstance(shown, EditMessageText)
    assert shown.text == f"дальше {first}"


async def test_temporary_failure_escapes_the_app():
    async def boom(message: Message, ctx):
        raise TemporaryFailure("database is away")

    def register(router, deps):
        router.message.register(boom, Command("boom"))

    shop = Shop(screens=[register])
    with pytest.raises(TemporaryFailure):
        await shop.feed(message("/boom"))

    # A failure while the context is built escapes too and runs no screen.
    screen = Recorder()
    shop = Shop(screens=[screen.register])
    shop.platform.state(shop.scopes[0]).failures.add("touch")
    with pytest.raises(TemporaryFailure):
        await shop.feed(message("/start"))
    assert screen.seen == []
    assert shop.bot().session.calls == []


async def test_unknown_bot_and_group_chats_are_not_handled():
    screen = Recorder()
    shop = Shop(screens=[screen.register])
    stranger = Bot("7999999999:example-token", session=FakeSession())

    await shop.app.feed(stranger, message("/start"))
    await shop.feed(message("/start", chat_type="group"))

    assert screen.seen == []
    assert stranger.session.calls == []
    assert shop.bot().session.calls == []
    assert shop.platform.state(shop.scopes[0]).customers == {}


async def test_switched_off_bot_is_not_handled():
    """A hosted-like resolver: the directory says whether the bot works (plan 7.3)."""
    platform = MemoryPlatform()
    scope = platform.add_shop()

    async def resolve(bot):
        handle = await platform.resolve(scope.bot_id)
        if handle is None or not handle.active or handle.scope.tg_bot_id != bot.id:
            return None
        return ShopContext(handle.scope, platform.backends(handle.scope))

    screen = Recorder()
    app = ShopApp(resolve, storage=MemoryStorage(), screens=[screen.register])
    bot = Bot(f"{scope.tg_bot_id}:example-token", session=FakeSession())
    await app.feed(bot, message("/start"))
    assert len(screen.seen) == 1

    platform.state(scope).bot_active = False
    await app.feed(bot, message("/start"))
    assert len(screen.seen) == 1


async def test_conversation_state_round_trip():
    seen = {}

    def register(router, deps):
        @router.message(Command("start"))
        async def start(message: Message, ctx):
            ctx.conversation.expect("promo_code", subscription="sub-1")
            await ctx.send("меню", [[ctx.button("Тариф", "plan", plan="p1", months=3)]])

        @router.callback_query(OnAction("plan", answers=True))
        async def plan(query: CallbackQuery, ctx, action):
            seen["plan"] = dict(action.data)
            await ctx.answer("ok")

        @router.message(Expecting("promo_code"), F.text)
        async def promo(message: Message, ctx):
            seen["promo"] = (message.text, dict(ctx.conversation.draft))
            ctx.conversation.finish()

        @router.message(F.text)
        async def other(message: Message, ctx):
            seen["other"] = message.text

    shop = Shop(screens=[register])
    await shop.feed(message("/start"))
    markup = shop.bot().session.sent()[-1].reply_markup
    callback = markup.inline_keyboard[0][0].callback_data
    assert callback.startswith("m:") and len(callback) <= 64

    await shop.feed(press(callback))
    assert seen["plan"] == {"plan": "p1", "months": 3}
    answers = [c for c in shop.bot().session.calls if isinstance(c, AnswerCallbackQuery)]
    assert [a.text for a in answers] == ["ok"]  # answered once, by the screen

    await shop.feed(message("SUMMER"))
    assert seen["promo"] == ("SUMMER", {"subscription": "sub-1"})
    await shop.feed(message("SUMMER"))
    assert seen["other"] == "SUMMER"  # the input was finished

    # Another user cannot press the first user's menu button.
    await shop.feed(press(callback, uid=502))
    assert "Меню устарело" in shop.bot().session.sent()[-1].text

    # The menu expires with its TTL.
    shop.platform.advance(timedelta(seconds=901))
    seen.clear()
    await shop.feed(press(callback))
    assert "plan" not in seen
    assert "Меню устарело" in shop.bot().session.sent()[-1].text


async def test_domain_error_shows_the_error_screen():
    def register(router, deps):
        @router.callback_query(OnStable("open"))
        async def open_(query: CallbackQuery, ctx):
            raise NotFound("Подписка не найдена.")

    shop = Shop(screens=[register])
    await shop.feed(press(stable_callback("open")))
    calls = shop.bot().session.calls
    assert isinstance(calls[0], AnswerCallbackQuery)
    [screen] = shop.bot().session.sent()
    assert screen.text == "<b>Страница не найдена</b>\n\nПодписка не найдена."


async def test_banned_customer_reaches_the_ban_hook_only():
    banned = []
    screen = Recorder()

    async def on_banned(ctx):
        banned.append(ctx.customer.id)

    shop = Shop(screens=[screen.register], on_banned=on_banned)
    await shop.feed(message("/start"))
    state = shop.platform.state(shop.scopes[0])
    customer_id = state.by_tg[501]
    state.customers[customer_id] = replace(
        state.customers[customer_id], banned_at=shop.platform.now()
    )

    await shop.feed(message("/start"))
    assert banned == [customer_id]
    assert len(screen.seen) == 1


async def test_extra_routers_come_first_and_get_the_context():
    seen = []
    extra = Router(name="admin")

    @extra.callback_query(F.data == "adm:stats")
    async def stats(query: CallbackQuery, ctx):
        seen.append(("admin", ctx.scope.bot_id))

    @extra.message(Command("start"))
    async def admin_start(message: Message, ctx):
        seen.append(("admin start", ctx.customer.tg_user_id))

    screen = Recorder()
    shop = Shop(screens=[screen.register], extra_routers=[extra])
    await shop.feed(press("adm:stats"))
    await shop.feed(message("/start"))

    assert seen == [("admin", shop.scopes[0].bot_id), ("admin start", 501)]
    assert screen.seen == []
    assert shop.bot().session.sent() == []  # a handled custom button is not a stale menu


async def test_failed_update_keeps_the_state_it_started_from():
    """A repeat after `TemporaryFailure` sees the awaited input the first attempt saw."""
    attempts = []

    def register(router, deps):
        @router.message(Command("start"))
        async def start(message: Message, ctx):
            ctx.conversation.expect("promo_code")

        @router.message(Expecting("promo_code"), F.text)
        async def promo(message: Message, ctx):
            ctx.conversation.finish()
            attempts.append(message.text)
            if len(attempts) == 1:
                raise TemporaryFailure("database is away")

    shop = Shop(screens=[register])
    await shop.feed(message("/start"))
    update = message("SUMMER")
    with pytest.raises(TemporaryFailure):
        await shop.feed(update)
    await shop.feed(update)
    assert attempts == ["SUMMER", "SUMMER"]


async def test_late_callback_answer_and_unknown_updates_do_not_fail():
    from aiogram.exceptions import TelegramBadRequest

    class TooOld(FakeSession):
        async def make_request(self, bot, method, timeout=None):
            if isinstance(method, AnswerCallbackQuery):
                self.calls.append(method)
                raise TelegramBadRequest(method=method, message="query is too old")
            return await super().make_request(bot, method, timeout)

    def register(router, deps):
        @router.callback_query(OnStable("open"))
        async def open_(query: CallbackQuery, ctx):
            pass

    shop = Shop(screens=[register])
    shop.bot().session = TooOld()
    await shop.feed(press(stable_callback("open")))
    assert len(shop.bot().session.calls) == 1

    assert await shop.feed({"update_id": 1, "brand_new_type": {"x": 1}}) is None
    assert await shop.feed({"update_id": "not a number"}) is None


# --- stable buttons (plan 3.4, spec 8.2) ---------------------------------------------------------


async def trial_for(shop, uid):
    """A customer of the first shop with a trial subscription; returns the subscription id."""
    await shop.feed(message("/hello", uid=uid))
    scope = shop.scopes[0]
    state = shop.platform.state(scope)
    customer_id = state.by_tg[uid]
    legal = await shop.platform.current(scope)
    await shop.platform.accept_terms(scope, customer_id, legal)
    subscription = await shop.platform.start_trial(scope, customer_id, f"trial-{uid}")
    return subscription.id


def stable_screens(seen):
    def register(router, deps):
        @router.callback_query(OnStable("renew", owner="subscription"))
        async def renew(query: CallbackQuery, ctx, action, subject):
            seen.append(("renew", subject.id, ctx.customer.tg_user_id))

        @router.callback_query(OnStable("main", "subscriptions"))
        async def menu(query: CallbackQuery, ctx, action):
            seen.append((action.name, None, ctx.customer.tg_user_id))

    return register


async def test_stable_button_checks_the_owner_of_its_id():
    seen = []
    shop = Shop(screens=[stable_screens(seen)])
    sid = await trial_for(shop, 501)
    await trial_for(shop, 502)

    await shop.feed(press(stable_callback("renew", sid), uid=501))
    assert seen == [("renew", sid, 501)]

    # Another customer pressing the same button gets "not found", the handler does not run.
    await shop.feed(press(stable_callback("renew", sid), uid=502))
    assert seen == [("renew", sid, 501)]
    assert shop.bot().session.sent()[-1].text.startswith("<b>Страница не найдена</b>")

    # A menu filter never takes a stable button, and an unknown stable action is a stale menu.
    await shop.feed(press(stable_callback("unknown", sid), uid=501))
    assert "Меню устарело" in shop.bot().session.sent()[-1].text
    await shop.feed(press(stable_callback("renew"), uid=501))  # renew without an id
    assert "Меню устарело" in shop.bot().session.sent()[-1].text


async def test_menu_filter_ignores_stable_buttons():
    seen = []

    def register(router, deps):
        @router.callback_query(OnAction("renew"))
        async def renew(query: CallbackQuery, ctx):
            seen.append("menu")

    shop = Shop(screens=[register])
    await shop.feed(press(stable_callback("renew", "sub-1")))
    assert seen == []
    assert "Меню устарело" in shop.bot().session.sent()[-1].text


async def test_buttons_of_old_reminders_still_work():
    seen = []
    shop = Shop(screens=[stable_screens(seen)])
    sid = await trial_for(shop, 501)

    await shop.feed(press(f"notice:renew:{sid}"))
    await shop.feed(press("notice:subscriptions"))
    await shop.feed(press("notice:main"))
    assert seen == [("renew", sid, 501), ("subscriptions", None, 501), ("main", None, 501)]

    await shop.feed(press(f"notice:renew:{sid}", uid=502))
    assert seen[-1] == ("main", None, 501)
    assert shop.bot().session.sent()[-1].text.startswith("<b>Страница не найдена</b>")


async def test_buttons_are_answered_before_the_handler_works():
    order = []

    def register(router, deps):
        @router.message(Command("start"))
        async def start(message: Message, ctx):
            await ctx.send("меню", [[ctx.button("Оплатить", "pay")]])

        @router.callback_query(OnAction("pay"))
        async def pay(query: CallbackQuery, ctx):
            answered = any(isinstance(c, AnswerCallbackQuery) for c in ctx.bot.session.calls)
            order.append(("menu answered before", answered))

        @router.callback_query(OnStable("main"))
        async def main(query: CallbackQuery, ctx):
            answered = any(isinstance(c, AnswerCallbackQuery) for c in ctx.bot.session.calls[-1:])
            order.append(("stable answered before", answered))

    shop = Shop(screens=[register])
    await shop.feed(message("/start"))
    callback = shop.bot().session.sent()[-1].reply_markup.inline_keyboard[0][0].callback_data
    await shop.feed(press(callback))
    await shop.feed(press("a:main"))
    assert order == [("menu answered before", True), ("stable answered before", True)]
    answers = [c for c in shop.bot().session.calls if isinstance(c, AnswerCallbackQuery)]
    assert len(answers) == 2  # once per button


# --- ban and Stars payments (spec 4.5, 8.2) ----------------------------------------------------


def successful_payment(uid=501):
    update = message("", uid=uid)
    update["message"].pop("text")
    update["message"]["successful_payment"] = {
        "currency": "XTR",
        "total_amount": 50,
        "invoice_payload": "payment-1",
        "telegram_payment_charge_id": "charge-1",
        "provider_payment_charge_id": "",
    }
    return update


def pre_checkout(uid=501):
    return {
        "update_id": next(_ids),
        "pre_checkout_query": {
            "id": f"pc{next(_ids)}",
            "from": user(uid),
            "currency": "XTR",
            "total_amount": 50,
            "invoice_payload": "payment-1",
        },
    }


async def test_banned_customer_payments_are_still_recorded():
    recorded, banned = [], []

    def register(router, deps):
        @router.message(F.successful_payment)
        async def paid(message: Message, ctx):
            recorded.append(message.successful_payment.telegram_payment_charge_id)

    async def on_banned(ctx):
        banned.append(ctx.update.event_type)

    shop = Shop(screens=[register], on_banned=on_banned)
    await shop.feed(message("/hello"))
    state = shop.platform.state(shop.scopes[0])
    customer_id = state.by_tg[501]
    state.customers[customer_id] = replace(
        state.customers[customer_id], banned_at=shop.platform.now()
    )

    await shop.feed(successful_payment())
    assert recorded == ["charge-1"]

    await shop.feed(pre_checkout())
    [answer] = [c for c in shop.bot().session.calls if isinstance(c, AnswerPreCheckoutQuery)]
    assert answer.ok is False
    assert answer.error_message == "Вы заблокированы и не можете использовать этого бота."
    assert banned == []


async def test_pre_checkout_without_a_screen_is_refused_at_once():
    shop = Shop()
    await shop.feed(pre_checkout())
    [answer] = shop.bot().session.calls
    assert isinstance(answer, AnswerPreCheckoutQuery)
    assert answer.ok is False


# --- permanent and temporary errors (spec 8.2, 8.5) --------------------------------------------


def failing(error, expecting=None):
    """/start waits for input and fails; any text records what the bot waits for."""

    def register(router, deps):
        @router.message(Command("start"))
        async def start(message: Message, ctx):
            ctx.conversation.expect("promo_code")
            raise error

        @router.message(F.text)
        async def text(message: Message, ctx):
            if expecting is not None:
                expecting.append(ctx.conversation.expecting)

    return register


@pytest.mark.parametrize(
    "error",
    [
        TemporaryFailure("database is away"),
        TelegramNetworkError(SendMessage(chat_id=1, text="x"), "timeout"),
        TelegramServerError(SendMessage(chat_id=1, text="x"), "bad gateway"),
        TelegramRetryAfter(SendMessage(chat_id=1, text="x"), "flood", 3),
    ],
)
async def test_errors_a_repeat_can_cure_reach_the_webhook(error):
    shop = Shop(screens=[failing(error)])
    with pytest.raises(type(error)):
        await shop.feed(message("/start"))
    assert shop.platform.state(shop.scopes[0]).sent == []


@pytest.mark.parametrize(
    "error",
    [
        KeyError("missing"),
        TelegramBadRequest(SendMessage(chat_id=1, text="x"), "can't parse entities"),
    ],
)
async def test_permanent_errors_end_the_update_with_an_alert(error):
    expecting = []
    shop = Shop(screens=[failing(error, expecting)])
    update = message("/start")

    assert await shop.feed(update) is None  # no exception: the webhook answers 200

    scope = shop.scopes[0]
    [alert] = shop.platform.state(scope).sent
    assert (alert.to, alert.text) == ("owner", "operations_attention")
    hour = shop.platform.now().strftime("%Y%m%d%H")
    assert alert.request_key == f"alert:{scope.bot_id}:{type(error).__name__}:test_app.start:{hour}"
    [screen] = shop.bot().session.sent()
    assert screen.text.startswith("<b>Действие не выполнено</b>")
    # The awaited input of the failed update is not kept.
    await shop.feed(message("SUMMER"))
    assert expecting == [None]


async def test_blocked_user_gets_no_error_screen():
    error = TelegramForbiddenError(SendMessage(chat_id=1, text="x"), "bot was blocked by the user")
    shop = Shop(screens=[failing(error)])
    await shop.feed(message("/start"))
    assert shop.bot().session.calls == []
    assert len(shop.platform.state(shop.scopes[0]).sent) == 1


async def test_failed_update_keeps_menu_buttons_but_not_the_input():
    seen = []

    def register(router, deps):
        @router.message(Command("start"))
        async def start(message: Message, ctx):
            ctx.conversation.expect("promo_code")
            await ctx.send("меню", [[ctx.button("Дальше", "next")]])
            raise TemporaryFailure("database is away after the menu was sent")

        @router.callback_query(OnAction("next"))
        async def next_(query: CallbackQuery, ctx):
            seen.append(("next", ctx.conversation.expecting))

        @router.message(F.text)
        async def text(message: Message, ctx):
            seen.append(("text", ctx.conversation.expecting))

    shop = Shop(screens=[register])
    with pytest.raises(TemporaryFailure):
        await shop.feed(message("/start"))
    callback = shop.bot().session.sent()[-1].reply_markup.inline_keyboard[0][0].callback_data
    await shop.feed(press(callback))
    await shop.feed(message("SUMMER"))
    assert seen == [("next", None), ("text", None)]


# --- events isolation -----------------------------------------------------------------------------


async def test_app_uses_the_events_isolation_it_is_given():
    from contextlib import asynccontextmanager

    from aiogram.fsm.storage.base import BaseEventIsolation

    class Recording(BaseEventIsolation):
        def __init__(self):
            self.keys = []

        @asynccontextmanager
        async def lock(self, key):
            self.keys.append(key)
            yield

        async def close(self):
            pass

    isolation = Recording()
    screen = Recorder()
    shop = Shop(screens=[screen.register], events_isolation=isolation)
    await shop.feed(message("/start"))
    [key] = isolation.keys
    assert (key.bot_id, key.chat_id, key.user_id) == (shop.scopes[0].tg_bot_id, 501, 501)
    assert len(screen.seen) == 1


async def test_one_alert_per_bug_and_hour():
    shop = Shop(screens=[failing(KeyError("missing"))])
    scope = shop.scopes[0]
    for _ in range(3):
        await shop.feed(message("/start"))
    assert len(shop.platform.state(scope).sent) == 1
    shop.platform.advance(timedelta(hours=1))
    await shop.feed(message("/start"))
    assert len(shop.platform.state(scope).sent) == 2
    assert len(shop.bot().session.sent()) == 4  # every user still gets the error screen


async def test_errors_while_building_the_context_escape():
    """Reading settings or the customer only reads: the update is repeated, not lost."""
    recorded = []

    def register(router, deps):
        @router.message(F.successful_payment)
        async def paid(message: Message, ctx):
            recorded.append(message.successful_payment.telegram_payment_charge_id)

    shop = Shop(screens=[register])

    async def broken_load(s):
        raise RuntimeError("settings storage is broken")

    shop.platform.load = broken_load
    with pytest.raises(RuntimeError):
        await shop.feed(successful_payment())
    assert recorded == []
    assert shop.bot().session.calls == []
    assert shop.platform.state(shop.scopes[0]).sent == []


def answering_twice(router, deps):
    @router.message(Command("start"))
    async def start(message: Message, ctx):
        await ctx.send("меню", [[ctx.button("Проверить", "check")]])

    @router.callback_query(OnAction("check"))
    async def check(query: CallbackQuery, ctx):
        await ctx.answer("Оплата ещё не пришла", alert=True)  # lost: already answered


async def test_lost_callback_answer_fails_in_strict_mode():
    shop = Shop(screens=[answering_twice])
    await shop.feed(message("/start"))
    callback = shop.bot().session.sent()[-1].reply_markup.inline_keyboard[0][0].callback_data
    with pytest.raises(ContextMisuse):
        await shop.feed(press(callback))


async def test_lost_callback_answer_is_logged_otherwise(caplog):
    shop = Shop(screens=[answering_twice], strict=False)
    await shop.feed(message("/start"))
    callback = shop.bot().session.sent()[-1].reply_markup.inline_keyboard[0][0].callback_data
    await shop.feed(press(callback))
    assert "callback already answered" in caplog.text
    answers = [c for c in shop.bot().session.calls if isinstance(c, AnswerCallbackQuery)]
    assert [a.text for a in answers] == [None]
