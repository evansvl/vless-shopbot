import asyncio
import json
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
from redis.exceptions import ConnectionError

from sunrise_bot.adapter import MenuAction
from sunrise_bot.admin_flow import AdminDraft
from sunrise_bot.conversations import PersistentConversations
from sunrise_bot.promo_admin import Draft


def application():
    return SimpleNamespace(
        actions={},
        checkout_generations={},
        promo_inputs={},
        menu_ttl=900,
        presenter=SimpleNamespace(fallback_labels={}),
        admin_flow=SimpleNamespace(drafts={}, capabilities_by_uid={}),
        admin_promos=SimpleNamespace(drafts={}),
        safety=SimpleNamespace(permits=lambda uid: True),
    )


def event(uid=101):
    return SimpleNamespace(
        from_user=SimpleNamespace(id=uid, is_bot=False),
        chat=SimpleNamespace(id=uid, type="private"),
        answer=AsyncMock(),
    )


async def test_menus_and_mutable_admin_drafts_survive_new_process_instances():
    redis = fakeredis.aioredis.FakeRedis()
    first = application()
    first.actions["s:test"] = MenuAction(
        "101", "checkout", {"quote_id": "durable-quote"}, time() + 900
    )
    first.presenter.fallback_labels["s:test"] = "Оплатить"
    first.admin_flow.drafts["101"] = AdminDraft("local-account-77", "product")
    first.admin_flow.drafts["101"].values["price"] = "199.00"
    first.admin_promos.drafts["101"] = Draft("local-account-77", time() + 900)
    first.promo_inputs["101"] = MenuAction("local-account-77", "promo", {}, time() + 900)
    first.checkout_generations["101"] = 3
    middleware = PersistentConversations(first, redis)
    await redis.set(middleware.prefix + "101", middleware.snapshot("101"))
    second = application()
    restored = PersistentConversations(second, redis)

    async def handler(event, data):
        assert second.actions["s:test"].data["quote_id"] == "durable-quote"
        assert second.presenter.fallback_labels["s:test"] == "Оплатить"
        assert second.checkout_generations["101"] == 3
        assert second.promo_inputs["101"].owner == "local-account-77"
        assert second.admin_promos.drafts["101"].owner == "local-account-77"
        second.admin_flow.drafts["101"].values["name"] = "Тариф"

    await restored(handler, event(), {})
    assert not second.actions and not second.admin_flow.drafts
    third = application()
    PersistentConversations(third, redis).restore("101", await redis.get(middleware.prefix + "101"))
    assert third.admin_flow.drafts["101"].values == {"price": "199.00", "name": "Тариф"}
    await redis.aclose()


async def test_concurrent_updates_preserve_checkout_generation():
    redis = fakeredis.aioredis.FakeRedis()
    app = application()
    middleware = PersistentConversations(app, redis)

    async def handler(event, data):
        value = app.checkout_generations.get("101", 0)
        await asyncio.sleep(0)
        app.checkout_generations["101"] = value + 1

    await asyncio.gather(*(middleware(handler, event(), {}) for _ in range(20)))
    saved = json.loads(await redis.get(middleware.prefix + "101"))
    assert saved["generation"] == 20
    assert not middleware._locks
    await redis.aclose()


async def test_redis_failure_blocks_handler_before_any_business_mutation(monkeypatch):
    redis = fakeredis.aioredis.FakeRedis()
    called = False

    async def fail(*args, **kwargs):
        raise ConnectionError("offline")

    async def handler(event, data):
        nonlocal called
        called = True

    monkeypatch.setattr(redis, "get", fail)
    incoming = event()
    await PersistentConversations(application(), redis)(handler, incoming, {})
    incoming.answer.assert_awaited_once_with("Меню временно недоступно. Повторите позже.")
    assert not called
    await redis.aclose()


async def test_invalid_owner_in_snapshot_cannot_inject_foreign_action():
    redis = fakeredis.aioredis.FakeRedis()
    app = application()
    middleware = PersistentConversations(app, redis)
    await redis.set(
        middleware.prefix + "101",
        json.dumps(
            {
                "version": 1,
                "actions": {
                    "s:foreign": {
                        "owner": "102",
                        "action": "checkout",
                        "data": {},
                        "expires": time() + 900,
                    }
                },
            }
        ),
    )

    async def handler(event, data):
        pytest.fail("Corrupted state must not reach business handlers")

    incoming = event()
    incoming.data = "s:foreign"
    incoming.message = SimpleNamespace(chat=incoming.chat)
    await middleware(handler, incoming, {})
    incoming.answer.assert_awaited_once_with(
        "Меню временно недоступно. Повторите позже.", show_alert=True
    )
    assert not app.actions
    await redis.aclose()


async def test_ambiguous_redis_save_does_not_report_a_committed_operation_as_failed(
    monkeypatch, caplog
):
    redis = fakeredis.aioredis.FakeRedis()
    app = application()
    middleware = PersistentConversations(app, redis)
    committed = []

    async def handler(event, data):
        committed.append("durable-order")
        app.checkout_generations["101"] = 1
        return "success"

    async def fail(*args, **kwargs):
        raise ConnectionError("private-error-text-must-not-be-logged")

    monkeypatch.setattr(redis, "set", fail)
    assert await middleware(handler, event(), {}) == "success"
    assert committed == ["durable-order"]
    assert not app.checkout_generations
    assert "operation=conversation_save" in caplog.text
    assert "private-error-text" not in caplog.text
    await redis.aclose()


def test_expiration_uses_wall_clock_and_authorization_is_not_persisted():
    app = application()
    middleware = PersistentConversations(app, None)
    app.actions["s:expired"] = MenuAction("101", "checkout", {}, time() - 1)
    app.admin_flow.capabilities_by_uid["101"] = {"settings_write"}
    raw = middleware.snapshot("101")
    assert "settings_write" not in raw and "s:expired" not in raw
    middleware.restore("101", raw)
    assert not app.admin_flow.capabilities_by_uid


async def test_real_dispatcher_keeps_old_buttons_and_checkout_identity_after_restart():
    from aiogram import Bot
    from port_reference.test_dispatcher import (
        FakeCommerce,
        callback_update,
        find_button,
        message_update,
    )
    from port_reference.test_presentation import TOKEN, FakeSession

    from shop_bot.standalone.safety import BotSafety
    from sunrise_bot.adapter import BotApplication

    redis = fakeredis.aioredis.FakeRedis()
    commerce = FakeCommerce()
    safety = BotSafety(frozenset({"700001"}), frozenset({"101"}))

    def instance():
        session = FakeSession()
        bot = Bot(TOKEN, session=session)
        return BotApplication(bot, commerce, safety, conversation_redis=redis), session

    app, session = instance()
    await app.dispatcher.feed_update(app.bot, message_update())
    for label in ("Подписки", "Повысить тариф", "Универсальный", "Без бонусов"):
        await app.dispatcher.feed_update(app.bot, callback_update(find_button(session, label)))
    checkout = find_button(session, "Создать заказ")
    await app.dispatcher.feed_update(app.bot, callback_update(checkout))
    assert len(commerce.orders) == 1
    await app.bot.session.close()
    app, session = instance()
    await app.dispatcher.feed_update(app.bot, callback_update(checkout))
    assert len(commerce.orders) == 1
    assert "Оплата получена" in session.calls[-1].text
    assert not app.actions
    await app.bot.session.close()
    await redis.aclose()
