"""Who reaches the Telegram admin of the core bot (row 3.7, design section 4) [S].

The real admin router of `standalone_app` over a real `Runtime` on Postgres. The admin list is
read on every update; a user who is not in it, a button left from before a removal and a group
chat reach no admin action: no call to `BotAdmin` and no audit or job row.
"""

from __future__ import annotations

import asyncio
from itertools import count

import fakeredis
import pytest
from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from core.test_app import FakeSession
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select

from shop_bot.standalone.compose import FLAG_ENV, application_for
from vless_shopbot_infrastructure.db import Audit, Job

from ..installation import CONTROLLER_TOKEN

OWNER, SECOND, STRANGER = 101, 102, 777_001
DATE = 1791384304
_ids = count(10_000)


class Console:
    """`BotAdmin` with every call recorded."""

    def __init__(self, real):
        self.real, self.calls = real, []

    def __getattr__(self, name):
        method = getattr(self.real, name)
        if not callable(method):
            return method  # `settings` and other plain attributes

        def call(*args, **kwargs):
            self.calls.append(name)
            return method(*args, **kwargs)

        return call


def message(text, uid, chat_type="private"):
    chat = {"id": uid if chat_type == "private" else -100500, "type": chat_type}
    if chat_type != "private":
        chat["title"] = "Example group"
    return {
        "update_id": next(_ids),
        "message": {
            "message_id": next(_ids),
            "date": DATE,
            "chat": chat,
            "from": {"id": uid, "is_bot": False, "first_name": "Пример"},
            "text": text,
        },
    }


def press(data, uid, chat_type="private"):
    update = message("меню", uid, chat_type)
    return {
        "update_id": update["update_id"],
        "callback_query": {
            "id": f"cb{next(_ids)}",
            "from": update["message"]["from"],
            "chat_instance": "ci",
            "data": data,
            "message": {**update["message"], "message_id": 7},
        },
    }


class Admin:
    """The core bot with the flag on, as `BotController` builds it, and its records."""

    def __init__(self, runtime, monkeypatch):
        from shop_bot.db.settings import update_setting

        update_setting("admin_telegram_id", f"{OWNER}, {SECOND}")
        self.runtime = runtime
        self.console = Console(runtime.console)
        monkeypatch.setattr(runtime, "console", self.console)
        self.session = FakeSession()
        self.bot = Bot(CONTROLLER_TOKEN, session=self.session)
        self.env = {FLAG_ENV: "1"}
        """The environment the bot reads: a test may set `ADMIN_TELEGRAM_ID` in it."""
        self.application = application_for(
            runtime, self.bot, env=self.env, redis=fakeredis.FakeAsyncRedis()
        )

    async def feed(self, update):
        await self.application.app.feed(self.bot, update)

    def screens(self):
        return [c for c in self.session.calls if isinstance(c, (SendMessage, EditMessageText))]

    def button(self, label):
        for call in reversed(self.screens()):
            for row in call.reply_markup.inline_keyboard if call.reply_markup else ():
                for button in row:
                    if label in button.text:
                        return button.callback_data
        raise AssertionError(f"no button {label!r}")

    def rows(self):
        with self.runtime.db.transaction() as session:
            return tuple(
                session.scalar(select(func.count()).select_from(table)) for table in (Audit, Job)
            )

    async def close(self):
        await self.application.app.close()


@pytest.fixture
async def admin(running_installation, monkeypatch):
    world = Admin(running_installation, monkeypatch)
    try:
        yield world
    finally:
        await world.close()


async def test_an_admin_opens_the_admin_panel_from_the_main_menu(admin):
    await admin.feed(message("/start", OWNER))
    data = admin.button("Админ-панель")
    assert data.startswith("m:")
    await admin.feed(press(data, OWNER))
    assert admin.console.calls == ["capabilities"]
    assert admin.screens()[-1].text.startswith("<b>🛠 Админ-панель</b>")
    # The stable callback of later notices leads to the same screen.
    await admin.feed(press("a:adm.menu", OWNER))
    assert admin.console.calls == ["capabilities", "capabilities"]


async def test_a_customer_sees_no_admin_entry_and_reaches_nothing(admin):
    await admin.feed(message("/start", STRANGER))
    labels = [b.text for row in admin.screens()[-1].reply_markup.inline_keyboard for b in row]
    assert not any("Админ-панель" in label for label in labels)
    before = admin.rows()
    for data in ("a:adm.menu", "a:admin", "m:admin"):
        await admin.feed(press(data, STRANGER))
    assert admin.console.calls == [] and admin.rows() == before


async def test_a_customer_replaying_the_admins_button_reaches_nothing(admin):
    await admin.feed(message("/start", OWNER))
    data = admin.button("Админ-панель")
    await admin.feed(message("/start", STRANGER))
    before = admin.rows()
    await admin.feed(press(data, STRANGER))
    assert admin.console.calls == [] and admin.rows() == before


async def test_a_removed_admin_is_refused_on_the_next_update(admin):
    from shop_bot.db.settings import update_setting

    await admin.feed(message("/start", SECOND))
    data = admin.button("Админ-панель")
    update_setting("admin_telegram_id", str(OWNER))  # no restart
    before = admin.rows()
    await admin.feed(press(data, SECOND))
    await admin.feed(press("a:adm.menu", SECOND))
    assert admin.console.calls == [] and admin.rows() == before
    labels = [b.text for row in admin.screens()[-1].reply_markup.inline_keyboard for b in row]
    assert not any("Админ-панель" in label for label in labels)


async def test_the_env_list_wins_for_the_admin_router(admin):
    admin.env["ADMIN_TELEGRAM_ID"] = str(SECOND)
    await admin.feed(press("a:adm.menu", OWNER))
    assert admin.console.calls == []
    await admin.feed(press("a:adm.menu", SECOND))
    assert admin.console.calls == ["capabilities"]


async def test_a_group_chat_reaches_nothing_even_for_an_admin(admin):
    await admin.feed(message("/start", OWNER))
    data = admin.button("Админ-панель")
    admin.session.calls.clear()
    before = admin.rows()
    await admin.feed(press(data, OWNER, "group"))
    await admin.feed(press("a:adm.menu", OWNER, "supergroup"))
    await admin.feed(message("/start", OWNER, "group"))
    assert admin.console.calls == [] and admin.rows() == before
    assert [type(c) for c in admin.session.calls if not isinstance(c, AnswerCallbackQuery)] == []


# Arbitrary updates from a customer: 5x the profile (500 at `make test-full`).

_CALLBACKS = st.one_of(
    st.text(max_size=64).filter(lambda s: len(s.encode()) <= 64),
    st.from_regex(r"\A(m|a):[a-z0-9_.:-]{0,40}\Z"),
    st.sampled_from(["a:adm.menu", "a:adm.user:1", "a:admin", "m:admin", "hw1:x", "admin"]),
    st.just("<admin token>"),
)
_TEXTS = st.one_of(
    st.text(min_size=1, max_size=200).filter(str.strip),
    st.sampled_from(["/admin", "/start", "/start admin", "Админ-панель", "/start web_" + "a" * 40]),
)


@settings(
    max_examples=5 * settings.default.max_examples,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(
    updates=st.lists(
        st.one_of(_CALLBACKS.map(lambda d: ("press", d)), _TEXTS.map(lambda t: ("text", t))),
        min_size=1,
        max_size=3,
    )
)
def test_no_customer_update_reaches_an_admin_action(world_loop, updates):
    admin, loop, token = world_loop
    before = admin.rows()
    calls = len(admin.console.calls)
    for kind, value in updates:
        if kind == "press":
            value = token if value == "<admin token>" else value
            loop.run_until_complete(admin.feed(press(value, STRANGER)))
        else:
            loop.run_until_complete(admin.feed(message(value, STRANGER)))
    assert len(admin.console.calls) == calls and admin.rows() == before


@pytest.fixture
def world_loop(running_installation, monkeypatch):
    """One app and one event loop for all the examples: the admin's real token included."""
    loop = asyncio.new_event_loop()
    admin = Admin(running_installation, monkeypatch)
    try:
        loop.run_until_complete(admin.feed(message("/start", OWNER)))
        token = admin.button("Админ-панель")
        loop.run_until_complete(admin.feed(message("/start", STRANGER)))
        admin.console.calls.clear()
        yield admin, loop, token
    finally:
        loop.run_until_complete(admin.close())
        loop.close()


async def test_is_admin_refuses_a_group_chat_by_itself():
    """`ShopMiddleware` already drops group chats; the admin filter does not rely on it."""
    from types import SimpleNamespace

    from aiogram.types import CallbackQuery, Message

    from shop_bot.standalone.telegram_admin.access import IsAdmin

    async def read(ctx=None):
        return frozenset({OWNER})

    ctx = SimpleNamespace(user=SimpleNamespace(id=OWNER), customer=SimpleNamespace(id="1"))
    guard = IsAdmin(read)
    for chat_type, expected in (("private", True), ("group", False), ("supergroup", False)):
        update = press("a:adm.menu", OWNER, chat_type)
        query = CallbackQuery.model_validate(update["callback_query"])
        sent = Message.model_validate(message("/start", OWNER, chat_type)["message"])
        assert await guard(query, ctx=ctx) is expected
        assert await guard(sent, ctx=ctx) is expected
    inline = CallbackQuery.model_validate(
        {
            "id": "cb",
            "from": {"id": OWNER, "is_bot": False, "first_name": "Пример"},
            "chat_instance": "ci",
            "data": "a:adm.menu",
            "inline_message_id": "x",
        }
    )
    assert await guard(inline, ctx=ctx) is False


async def test_is_admin_accepts_an_old_button_in_the_admins_own_private_chat():
    """Review of 010d612: a button under a message Telegram no longer gives (date 0)."""
    from types import SimpleNamespace

    from aiogram.types import CallbackQuery, InaccessibleMessage

    from shop_bot.standalone.telegram_admin.access import IsAdmin

    async def read(ctx=None):
        return frozenset({OWNER})

    ctx = SimpleNamespace(user=SimpleNamespace(id=OWNER), customer=SimpleNamespace(id="1"))
    guard = IsAdmin(read)

    def old(chat):
        query = CallbackQuery.model_validate(
            {
                "id": "cb",
                "from": {"id": OWNER, "is_bot": False, "first_name": "Пример"},
                "chat_instance": "ci",
                "data": "a:adm.menu",
                "message": {"chat": chat, "message_id": 7, "date": 0},
            }
        )
        assert isinstance(query.message, InaccessibleMessage)
        return query

    assert await guard(old({"id": OWNER, "type": "private"}), ctx=ctx) is True
    assert await guard(old({"id": SECOND, "type": "private"}), ctx=ctx) is False
    group = {"id": -100500, "type": "group", "title": "Example group"}
    assert await guard(old(group), ctx=ctx) is False


async def test_the_admin_list_is_read_once_per_update(running_installation, monkeypatch):
    """Review of 010d612: the filter, the gate and the menu share one reading per update."""
    from shop_bot.standalone import settings as standalone_settings

    real, reads = standalone_settings.current_admin_ids, []

    def counted(*args, **kwargs):
        # The reads of the core bot (`admin_ids`), not those of `BotAdmin.authorize_admin`.
        if len(args) == 2 and args[1] is world.env:
            reads.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(standalone_settings, "current_admin_ids", counted)
    world = Admin(running_installation, monkeypatch)
    try:
        per_update = []

        async def feed(update):
            before = len(reads)
            await world.feed(update)
            per_update.append(len(reads) - before)

        await feed(message("/start", OWNER))  # the menu
        await feed(press(world.button("Админ-панель"), OWNER))  # the filter
        await feed(press(world.button("Главное меню"), OWNER))  # the filter, then the menu
        assert world.screens()[-1].text.startswith("<b>")
        assert world.console.calls == ["capabilities"]
        assert per_update == [1, 1, 1]
    finally:
        await world.close()


def unguarded(router, guarded=frozenset()):
    """(router, observer) pairs with handlers and no `IsAdmin` root filter on the way down.

    aiogram checks an observer's root filters before its handlers and before its sub-routers,
    so a guard on an ancestor's observer of the same update type covers the sub-routers too.
    """
    from shop_bot.standalone.telegram_admin.access import IsAdmin

    found = []
    here = set(guarded)
    for name, observer in router.observers.items():
        if any(isinstance(f.callback, IsAdmin) for f in observer._handler.filters):
            here.add(name)
    for name, observer in router.observers.items():
        if name != "error" and observer.handlers and name not in here:
            found.append((router.name, name))
    for child in router.sub_routers:
        found += unguarded(child, frozenset(here))
    return found


async def _no_admins(ctx=None):
    return frozenset()


def test_every_admin_handler_is_behind_is_admin():
    """Review of 83188d5: every update type, the sub-routers included (structural)."""
    from shop_bot.standalone.telegram_admin.router import admin_router

    router = admin_router(None, _no_admins)
    assert unguarded(router) == []
    assert router.callback_query.handlers  # the walk sees the real handlers


def test_the_walk_finds_a_handler_added_without_the_guard():
    """The structural check bites: a sub-router text handler, an edited_message handler."""
    from aiogram import Router

    from shop_bot.standalone.telegram_admin.router import admin_router

    async def handler(message):
        return None

    router = admin_router(None, _no_admins)
    child = Router(name="example.drafts")
    child.message.register(handler)
    router.include_router(child)
    assert unguarded(router) == []  # the root filter of `message` covers the child

    bare = Router(name="example.bare")
    bare.message.register(handler)
    assert unguarded(bare) == [("example.bare", "message")]
    router = admin_router(None, _no_admins)
    router.edited_message.register(handler)
    assert unguarded(router) == []


async def test_a_customer_text_or_edit_reaches_no_admin_text_handler(
    running_installation, monkeypatch
):
    """Review of 83188d5: an admin text input (any text here) is not reached by a non-admin."""
    from shop_bot.standalone.telegram_admin import router as router_module

    reached, real = [], router_module.admin_router

    def with_text_input(*args):
        router = real(*args)

        async def draft_text(message):
            reached.append((message.from_user.id, "edit" if message.edit_date else "text"))

        router.message.register(draft_text)
        router.edited_message.register(draft_text)
        return router

    monkeypatch.setattr(router_module, "admin_router", with_text_input)
    world = Admin(running_installation, monkeypatch)
    try:
        for uid in (STRANGER, OWNER):
            sent = message("пример текста", uid)
            await world.feed(sent)
            edited = {**sent["message"], "edit_date": DATE + 1, "text": "правка"}
            await world.feed({"update_id": next(_ids), "edited_message": edited})
        assert reached == [(OWNER, "text"), (OWNER, "edit")]
    finally:
        await world.close()
