import asyncio
import signal
import threading

from waitress import create_server

from shop_bot.bot_controller import BotController
from shop_bot.core.asyncio import run_sync
from shop_bot.core.config import get_settings
from shop_bot.core.instance import single_instance
from shop_bot.core.logging import configure_logging
from shop_bot.db.migrations import initialize_db
from shop_bot.db.notifications import recover_interrupted
from shop_bot.services.scheduler import run_scheduler
from shop_bot.services.settings import initialize_credentials
from shop_bot.web.app import create_webhook_app


async def run(stop_event):
    settings = get_settings()
    runtime = None
    if settings.customer_runtime:
        from shop_bot.port.context import install
        from shop_bot.port.runtime import Runtime

        runtime = await run_sync(Runtime)
        install(runtime)
    controller = BotController()
    controller.set_loop(asyncio.get_running_loop())
    app = create_webhook_app(controller)
    server = create_server(app, host=settings.web_host, port=settings.web_port, threads=6)
    thread = threading.Thread(target=server.run, name="web", daemon=True)
    thread.start()
    scheduler = asyncio.create_task(
        runtime.work() if runtime else run_scheduler(controller), name="scheduler"
    )
    try:
        if settings.bot_autostart:
            await controller.start("shop")
            await controller.start("support")
        await stop_event.wait()
    finally:
        await run_sync(server.close)
        # Do not release the process lock while a web worker can still mutate Remnawave.
        # The container's grace deadline may terminate us; durable operations recover then.
        await run_sync(server.task_dispatcher.shutdown, timeout=float("inf"))
        scheduler.cancel()
        await asyncio.gather(scheduler, return_exceptions=True)
        await controller.close()
        await asyncio.to_thread(thread.join, 5)
        if runtime:
            from shop_bot.port.context import install

            await run_sync(runtime.close)
            install(None)


def main():
    configure_logging()
    settings = get_settings()
    settings.validate_startup()
    with single_instance(settings.database_path):
        initialize_db()
        initialize_credentials()
        recover_interrupted()
        _serve()


def _serve():
    # signal.signal works on Windows and Linux; cancellation stays on the owning event loop.
    with asyncio.Runner() as runner:
        event = asyncio.Event()
        loop = runner.get_loop()

        def stop(*_):
            loop.call_soon_threadsafe(event.set)

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, stop)
        runner.run(run(event))
