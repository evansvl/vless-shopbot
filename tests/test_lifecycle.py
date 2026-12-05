import asyncio

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession

from shop_bot.bot_controller import BotController
from shop_bot.core.config import get_settings
from shop_bot.db.settings import update_setting


def configure(monkeypatch):
    monkeypatch.setenv("APPLICATION_URL", "https://shop.example")
    get_settings.cache_clear()
    for key, value in dict(
        telegram_bot_token="123456:test-token",
        telegram_bot_username="shop",
        admin_telegram_id="100",
        remnawave_base_url="https://panel.example",
        remnawave_api_token="secret",
    ).items():
        update_setting(key, value)


class Telegram:
    """Webhook registration and session closing, without the network."""

    def __init__(self, monkeypatch):
        self.calls, self.closed, self.delete_ok = [], 0, True
        close = AiohttpSession.close

        async def set_webhook(bot, url, **kwargs):
            self.calls.append(("set", url, kwargs["secret_token"]))
            return True

        async def delete_webhook(bot, **kwargs):
            self.calls.append(("delete", kwargs["drop_pending_updates"]))
            return self.delete_ok

        async def closing(session):
            self.closed += 1
            await close(session)

        monkeypatch.setattr(Bot, "set_webhook", set_webhook)
        monkeypatch.setattr(Bot, "delete_webhook", delete_webhook)
        monkeypatch.setattr(AiohttpSession, "close", closing)


def assert_released(controller):
    assert not controller.bots and not controller.control_bots
    assert not controller.dispatchers and not controller.webhook_secrets


async def test_bot_start_stop_restart_closes_session(monkeypatch):
    configure(monkeypatch)
    telegram = Telegram(monkeypatch)
    controller = BotController()
    controller.set_loop(asyncio.get_running_loop())
    assert (await controller.start("shop"))["status"] == "success"
    assert controller.get_status()["shop_bot_running"]
    assert (await controller.start("shop"))["status"] == "error"
    assert (await controller.stop("shop"))["status"] == "success"
    assert not controller.get_status()["shop_bot_running"]
    assert_released(controller)
    # The bot and its control bot each own a session.
    assert telegram.closed == 2
    assert (await controller.start("shop"))["status"] == "success"
    await controller.close()
    assert telegram.closed == 4
    assert_released(controller)
    assert not controller.tasks
    # Shutdown keeps the webhook registered so Telegram holds updates until the next start.
    assert [call[0] for call in telegram.calls] == ["set", "delete", "set"]


async def test_invalid_token_never_starts():
    controller = BotController()
    assert (await controller.start("shop"))["status"] == "error"
    assert not controller.get_status()["shop_bot_running"]


async def test_real_dispatcher_stops_without_orphan_webhook(monkeypatch):
    configure(monkeypatch)
    telegram = Telegram(monkeypatch)
    controller = BotController()
    controller.set_loop(asyncio.get_running_loop())
    assert (await controller.start("shop"))["status"] == "success"
    _, url, secret = telegram.calls[0]
    assert url == "https://shop.example/telegram-webhook?bot=shop"
    assert controller.receive_webhook("shop", {}, "wrong-secret") == 403
    telegram.delete_ok = False
    assert (await controller.stop("shop"))["status"] == "error"
    assert controller.get_status()["shop_bot_running"]
    assert controller.webhook_secrets["shop"] == secret
    telegram.delete_ok = True
    assert (await asyncio.wait_for(controller.stop("shop"), 2))["status"] == "success"
    assert telegram.calls[1:] == [("delete", False), ("delete", False)]
    assert not controller.tasks
    assert_released(controller)
    assert controller.receive_webhook("shop", {}, secret) == 403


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
