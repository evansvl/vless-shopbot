import asyncio

from aiogram import Bot

from shop_bot.bot_controller import BotController
from shop_bot.db.settings import update_setting


async def test_bot_start_stop_restart_closes_session(monkeypatch):
    controller = BotController()
    controller.set_loop(asyncio.get_running_loop())
    for key, value in dict(
        telegram_bot_token="123456:test-token",
        telegram_bot_username="shop",
        admin_telegram_id="100",
        remnawave_base_url="https://panel.example",
        remnawave_api_token="secret",
    ).items():
        update_setting(key, value)
    closed = []

    async def poll(name):
        controller.bots[name] = Bot("123456:test-token")
        try:
            await asyncio.Event().wait()
        finally:
            await controller.bots.pop(name).session.close()
            closed.append(name)

    monkeypatch.setattr(controller, "_poll", poll)
    assert (await controller.start("shop"))["status"] == "success"
    await asyncio.sleep(0)
    assert controller.get_status()["shop_bot_running"]
    assert (await controller.start("shop"))["status"] == "error"
    await controller.stop("shop")
    assert not controller.get_status()["shop_bot_running"]
    await controller.start("shop")
    await asyncio.sleep(0)
    await controller.close()
    assert closed == ["shop", "shop"]


async def test_invalid_token_never_starts():
    controller = BotController()
    assert (await controller.start("shop"))["status"] == "error"
    assert not controller.get_status()["shop_bot_running"]


async def test_real_dispatcher_stops_without_orphan_polling(monkeypatch):
    from aiogram import Dispatcher

    controller = BotController()
    for key, value in dict(
        telegram_bot_token="123456:test-token",
        telegram_bot_username="shop",
        admin_telegram_id="100",
        remnawave_base_url="https://panel.example",
        remnawave_api_token="secret",
    ).items():
        update_setting(key, value)
    polling = asyncio.Event()
    stopped = asyncio.Event()

    async def fake_poll(self, bot, **kwargs):
        polling.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(Dispatcher, "_polling", fake_poll)
    await controller.start("shop")
    await asyncio.wait_for(polling.wait(), 2)
    await asyncio.wait_for(controller.stop("shop"), 2)
    assert stopped.is_set()
    assert not controller.bots
    assert not controller.dispatchers


async def test_shutdown_keeps_ownership_until_web_workers_finish(monkeypatch):
    import threading

    from shop_bot import main
    from shop_bot.core.config import get_settings

    monkeypatch.setenv("BOT_AUTOSTART", "false")
    get_settings.cache_clear()
    listener_closed, draining, release = threading.Event(), threading.Event(), threading.Event()
    closed = []

    class Dispatcher:
        def shutdown(self, *, timeout):
            assert timeout == float("inf")
            assert listener_closed.is_set()
            draining.set()
            assert release.wait(3)

    class Server:
        task_dispatcher = Dispatcher()

        def run(self):
            listener_closed.wait(3)

        def close(self):
            listener_closed.set()

    class Controller:
        def set_loop(self, loop):
            pass

        async def close(self):
            assert release.is_set()
            closed.append(True)

    async def scheduler(controller):
        await asyncio.Event().wait()

    monkeypatch.setattr(main, "BotController", Controller)
    monkeypatch.setattr(main, "create_webhook_app", lambda controller: object())
    monkeypatch.setattr(main, "create_server", lambda *args, **kwargs: Server())
    monkeypatch.setattr(main, "run_scheduler", scheduler)
    stop = asyncio.Event()
    stop.set()
    task = asyncio.create_task(main.run(stop))
    assert await asyncio.to_thread(draining.wait, 2)
    assert not task.done()
    release.set()
    await asyncio.wait_for(task, 2)
    assert closed == [True]
