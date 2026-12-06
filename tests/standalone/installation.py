"""A real `Runtime` on a fresh standalone database, as `python -m shop_bot` installs it.

The fixture `running_installation` is shared by the controller tests (test_compose.py) and
the Telegram admin tests (row 3.7); conftest.py makes it available to the whole directory.
"""

from __future__ import annotations

from types import SimpleNamespace

import fakeredis
import pytest
from aiogram import Bot

CONTROLLER_TOKEN = "700001:" + "x" * 35


@pytest.fixture
def running_installation(standalone_database, monkeypatch, payment_credentials):
    """A real `Runtime` on a fresh standalone database, installed like `python -m shop_bot`."""
    from aiogram.client.session.aiohttp import AiohttpSession

    from shop_bot.core.config import get_settings
    from shop_bot.db.settings import update_setting
    from shop_bot.port.context import install
    from shop_bot.port.runtime import Runtime

    monkeypatch.setenv("APPLICATION_URL", "https://shop.example")
    get_settings.cache_clear()
    for key, value in dict(
        telegram_bot_token=CONTROLLER_TOKEN,
        telegram_bot_username="example_shop_bot",
        admin_telegram_id="101",
        remnawave_base_url="https://panel.example",
        remnawave_api_token="test-panel-secret",
        force_subscription="false",
    ).items():
        update_setting(key, value)
    server = fakeredis.FakeServer()
    monkeypatch.setattr(
        "shop_bot.port.runtime.Redis.from_url", lambda *a, **k: fakeredis.FakeRedis(server=server)
    )
    monkeypatch.setattr(
        "shop_bot.port.runtime.AsyncRedis.from_url",
        lambda *a, **k: fakeredis.FakeAsyncRedis(server=server),
    )
    monkeypatch.setattr(
        "redis.asyncio.Redis.from_url", lambda *a, **k: fakeredis.FakeAsyncRedis(server=server)
    )

    async def set_webhook(bot, url, **kwargs):
        return True

    async def delete_webhook(bot, **kwargs):
        return True

    monkeypatch.setattr(Bot, "set_webhook", set_webhook)
    monkeypatch.setattr(Bot, "delete_webhook", delete_webhook)
    monkeypatch.setattr(AiohttpSession, "make_request", no_network)
    stores = SimpleNamespace(
        postgres_url=lambda: standalone_database, redis_url=lambda: "redis://localhost/0"
    )
    runtime = Runtime(stores)
    install(runtime)
    try:
        yield runtime
    finally:
        install(None)
        runtime.close()


async def no_network(self, bot, method, timeout=None):
    raise AssertionError(f"unexpected Telegram call {type(method).__name__}")
