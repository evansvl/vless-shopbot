"""Row 3.8, commit 4a: conversation state of the standalone bot in Redis (old test_port_conversations).

The core screens on the memory ports, with the standalone `ConversationStorage` and
`ConversationLock` over fakeredis: what a new process finds, how updates of one user are
serialized, and what a failed save after a done update does. Also: a regular button works with
the admin router built without the notice secret (old test_owner_ui_round4).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import fakeredis
import pytest
from aiogram import Bot
from aiogram.filters import Command
from aiogram.fsm.storage.base import DefaultKeyBuilder, StorageKey
from aiogram.types import Message
from core.screens.fixture import (
    PROMO_CODE,
    SECOND_SID,
    UID,
    Fixture,
    MemoryScreens,
    seed,
)
from core.screens.runner import RecordingSession, World, callback_update, message_update
from redis.exceptions import ConnectionError as RedisConnectionError

from shop_bot.standalone.compose import ConversationStorage
from vless_shopbot_core.app import ShopApp, ShopContext, StaticResolver
from vless_shopbot_core.conversations import MENU_TTL
from vless_shopbot_core.errors import TemporaryFailure
from vless_shopbot_core.models import Promo
from vless_shopbot_core.texts import TEXTS, render

ERROR_TITLE = TEXTS["error_title"].default


def storage_on(redis) -> ConversationStorage:
    """The standalone storage (`conversation_storage`) without a `StandaloneContext`."""
    return ConversationStorage(
        redis,
        key_builder=DefaultKeyBuilder(prefix="shopbot:example:conversations", with_bot_id=True),
        state_ttl=MENU_TTL,
        data_ttl=MENU_TTL,
    )


def app_on(world: World, storage: ConversationStorage, screens=None, **options) -> ShopApp:
    """A new process: a new `ShopApp` over the same ports and the same Redis."""
    shop = ShopContext(world.scope, world.harness.backends(world.scope))
    return ShopApp(
        StaticResolver({world.scope.tg_bot_id: shop}),
        storage=storage,
        events_isolation=storage.create_isolation(),
        screens=screens,
        strict=True,
        **options,
    )


async def seeded_world(redis) -> World:
    backend = MemoryScreens()
    seeded = await seed(backend, Fixture())
    session = RecordingSession(seeded.scope.tg_bot_id)
    bot = Bot(f"{seeded.scope.tg_bot_id}:example-token", session=session)
    world = World(backend, seeded, None, bot, session)  # type: ignore[arg-type]
    world.app = app_on(world, storage_on(redis))
    return world


async def send(world: World, text: str) -> dict:
    update = message_update(world, text)
    await world.app.feed(world.bot, update)
    return update


async def press(world: World, label: str) -> dict:
    data, message_id = world.session.find(label)
    update = callback_update(world, data, message_id)
    await world.app.feed(world.bot, update)
    return update


def last_text(world: World) -> str:
    return next(c.text for c in reversed(world.session.calls) if getattr(c, "text", None))


async def restart(world: World, redis) -> None:
    await world.app.dispatcher.fsm.events_isolation.close()
    world.app = app_on(world, storage_on(redis))


# A new process keeps buttons, the awaited input and its data


async def test_a_new_process_keeps_the_awaited_code_the_buttons_and_their_data():
    redis = fakeredis.FakeAsyncRedis()
    world = await seeded_world(redis)
    ports = world.harness.backends(world.scope)
    days = Promo(code="DAYS7", reward_type="free_days", reward_days=7, tariff_id="standard")
    await world.harness.add_promo(world.scope, days)
    try:
        await send(world, "/promo")
        await restart(world, redis)
        await send(world, PROMO_CODE)  # the input awaited by the first process
        assert render("promo_pending") in last_text(world)
        active = await ports.promos.active(world.scope, world.seeded.customer_id)
        assert active is not None and active.code == PROMO_CODE

        await send(world, "/promo")
        await send(world, "DAYS7")
        await restart(world, redis)
        await press(world, "Универсальный")  # a menu button of the previous process
        assert "Подписка: Универсальный" in last_text(world)
        subs = {
            s.id: s for s in await ports.subscriptions.list(world.scope, world.seeded.customer_id)
        }
        before = subs[SECOND_SID].expires_at

        await restart(world, redis)
        confirm = await press(world, "Подтвердить")
        assert render("promo_claimed") in last_text(world)
        # Telegram repeats the update to yet another process: the days are added once.
        await restart(world, redis)
        await world.app.feed(world.bot, confirm)
        assert ERROR_TITLE not in last_text(world)
        sub = await ports.subscriptions.get(world.scope, world.seeded.customer_id, SECOND_SID)
        assert sub.expires_at == before + timedelta(days=7)
    finally:
        await world.app.close()


# Updates of one user are serialized across processes


def counter(router, deps):
    """Each /count reads a number from the dialog, yields, and stores it plus one."""

    @router.message(Command("count"))
    async def count(message: Message, ctx):
        seen = int(ctx.conversation.draft.get("n", 0))
        await asyncio.sleep(0.01)
        ctx.conversation.expect("counter", n=seen + 1)
        await ctx.send(str(seen + 1))


async def test_concurrent_updates_of_one_user_are_serialized_over_redis():
    redis = fakeredis.FakeAsyncRedis()
    world = await seeded_world(redis)
    first = app_on(world, storage_on(redis), screens=[counter])
    second = app_on(world, storage_on(redis), screens=[counter])
    updates = [message_update(world, "/count") for _ in range(10)]
    await asyncio.gather(
        *(
            (first if index % 2 else second).feed(world.bot, update)
            for index, update in enumerate(updates)
        )
    )
    key = StorageKey(bot_id=world.bot.id, chat_id=UID, user_id=UID)
    state = (await first.storage.get_data(key))["shop"]
    assert state["input"]["d"] == {"n": 10}
    assert sorted(int(c.text) for c in world.session.calls if hasattr(c, "text")) == list(
        range(1, 11)
    )
    assert not [k for k in await redis.keys("*") if k.endswith(b":lock")]  # all released
    for app in (first, second, world.app):
        await app.dispatcher.fsm.events_isolation.close()


async def test_a_lock_held_too_long_is_a_temporary_failure():
    redis = fakeredis.FakeAsyncRedis()
    world = await seeded_world(redis)
    storage = storage_on(redis)
    shop = ShopContext(world.scope, world.harness.backends(world.scope))
    isolation = storage.create_isolation(lock_kwargs={"timeout": 60, "blocking_timeout": 0.05})
    app = ShopApp(
        StaticResolver({world.scope.tg_bot_id: shop}),
        storage=storage,
        events_isolation=isolation,
        screens=[counter],
        strict=True,
    )
    key = StorageKey(bot_id=world.bot.id, chat_id=UID, user_id=UID)
    held = redis.lock(storage.key_builder.build(key, "lock"), timeout=60)
    assert await held.acquire()
    with pytest.raises(TemporaryFailure):
        await app.feed(world.bot, message_update(world, "/count"))
    assert world.session.calls == []  # the update did not run: Telegram repeats it
    await held.release()
    await app.feed(world.bot, message_update(world, "/count"))
    assert world.session.calls[-1].text == "1"
    await app.close()


# A failed save after a done update


async def test_a_failed_save_after_a_done_update_is_no_error_screen(monkeypatch, caplog):
    redis = fakeredis.FakeAsyncRedis()
    world = await seeded_world(redis)
    ports = world.harness.backends(world.scope)
    await send(world, "/promo")

    original = redis.set

    async def lost(name, *args, **kwargs):
        # The lock is taken with SET too: only the save of the dialog data is lost.
        if str(name).endswith(":data"):
            raise RedisConnectionError("private-error-text-must-not-be-logged")
        return await original(name, *args, **kwargs)

    monkeypatch.setattr(redis, "set", lost)
    caplog.set_level(logging.INFO)
    with pytest.raises(TemporaryFailure):  # Telegram repeats the update; ports are idempotent
        await send(world, PROMO_CODE)
    # The code was taken and the customer saw it; no error screen for a done action.
    active = await ports.promos.active(world.scope, world.seeded.customer_id)
    assert active is not None and active.code == PROMO_CODE
    assert render("promo_pending") in last_text(world)
    assert not any(ERROR_TITLE in (getattr(c, "text", "") or "") for c in world.session.calls)
    assert "operation=conversation_save" in caplog.text
    assert "private-error-text" not in caplog.text
    monkeypatch.undo()
    await world.app.close()


# A regular button without the notice secret


async def test_a_regular_button_works_with_the_admin_router_without_a_secret():
    from shop_bot.standalone.telegram_admin.router import admin_router
    from vless_shopbot_core.bot import default_screens

    async def admins(ctx=None):
        return frozenset({UID})

    redis = fakeredis.FakeAsyncRedis()
    world = await seeded_world(redis)
    world.app = app_on(
        world,
        storage_on(redis),
        screens=default_screens(),
        extra_routers=[admin_router(None, admins, None, None)],
    )
    try:
        await send(world, "/start")
        await press(world, "Профиль")
        assert last_text(world).startswith("<b>🪪 Профиль</b>")
        # A signed owner button cannot be checked without the secret: no error, no admin screen.
        world.session.calls.clear()
        message_id = world.session.last_message_id()
        await world.app.feed(world.bot, callback_update(world, "hw1:p:forged", message_id))
        assert not any(ERROR_TITLE in (getattr(c, "text", "") or "") for c in world.session.calls)
    finally:
        await world.app.close()
