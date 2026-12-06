import asyncio
import hashlib
import hmac
import logging
from urllib.parse import urlencode, urlsplit

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import SimpleEventIsolation

from shop_bot.bot.appearance import EmojiFallback
from shop_bot.bot.handlers import get_user_router
from shop_bot.bot.middlewares import ActivityMiddleware, SafetyMiddleware
from shop_bot.bot.storage import SQLiteStorage
from shop_bot.bot.support_handlers import get_support_router
from shop_bot.core.config import get_settings
from shop_bot.db.settings import get_setting
from shop_bot.standalone import compose

log = logging.getLogger(__name__)


class BotController:
    def __init__(self):
        self._loop = None
        self.tasks = {}
        self.bots = {}
        self.control_bots = {}
        self.dispatchers = {}
        self.applications = {}
        self.webhook_secrets = {}

    def set_loop(self, loop):
        self._loop = loop

    def get_bot_instance(self):
        return self.bots.get("shop")

    def get_status(self):
        return {
            name + "_bot_running": name in self.tasks and not self.tasks[name].done()
            for name in ("shop", "support")
        }

    @staticmethod
    def _secret(name, token):
        key = get_settings().session_secret.get_secret_value().encode()
        fingerprint = hashlib.sha256(token.encode()).hexdigest()
        message = ("telegram-webhook:" + name + ":" + fingerprint).encode()
        return hmac.new(key, message, hashlib.sha256).hexdigest()

    def _webhook_url(self, name):
        base = get_settings().application_url.rstrip("/")
        return base + "/telegram-webhook?" + urlencode({"bot": name})

    async def _serve_webhook(self, name, ready):
        bot = None
        control_bot = None
        alerts = None
        delivery = None
        activity = ActivityMiddleware()
        stopping = asyncio.Event()
        try:
            token = get_setting("telegram_bot_token" if name == "shop" else "support_bot_token")
            bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
            control_bot = Bot(token=token)
            bot.session.middleware(EmojiFallback())
            self.bots[name] = bot
            self.control_bots[name] = control_bot
            from shop_bot.port.context import current

            runtime = current() if name == "shop" else None
            # The core ShopApp behind SHOPBOT_CORE_APP, otherwise the old BotApplication.
            application = compose.application_for(runtime, bot) if runtime else None
            if application:
                self.applications[name] = application
            dp = (
                application.dispatcher
                if application
                else Dispatcher(storage=SQLiteStorage(), events_isolation=SimpleEventIsolation())
            )
            self.dispatchers[name] = dp
            dp.message.outer_middleware(activity)
            dp.callback_query.outer_middleware(activity)
            if application:

                async def deliver_alerts():
                    # The core bot also runs its due jobs here: a kept stars payment and the
                    # payment checks (`StandaloneShop.run_due_jobs`); the old bot has none.
                    run_jobs = getattr(application, "run_due_jobs", None)
                    while True:
                        try:
                            await application.deliver_owner_alerts()
                        except Exception as error:
                            log.error("operation=owner_alerts error_type=%s", type(error).__name__)
                        if run_jobs is not None:
                            try:
                                await run_jobs()
                            except Exception as error:
                                log.error("operation=core_jobs error_type=%s", type(error).__name__)
                        await asyncio.sleep(30)

                alerts = asyncio.create_task(deliver_alerts(), name="owner-alerts")
                # Outbox rows and device alerts, every few seconds, never delaying the jobs above.
                delivery = asyncio.create_task(
                    compose.delivery_loop(compose.delivery_for(runtime, bot, application)),
                    name="outbox-delivery",
                )
            elif name == "shop":
                dp.message.outer_middleware(SafetyMiddleware())
                dp.callback_query.outer_middleware(SafetyMiddleware())
                dp.include_router(get_user_router())
            else:
                dp.include_router(get_support_router(int(get_setting("support_group_id"))))

            secret = self._secret(name, token)
            self.webhook_secrets[name] = secret
            registered = await control_bot.set_webhook(
                self._webhook_url(name),
                secret_token=secret,
                allowed_updates=dp.resolve_used_update_types(),
                max_connections=3,
                drop_pending_updates=False,
            )
            if not registered:
                raise RuntimeError("telegram_webhook_registration_failed")
            if not ready.done():
                ready.set_result({"status": "success", "message": "Webhook Telegram настроен."})
            await stopping.wait()
        except asyncio.CancelledError:
            if not ready.done():
                ready.set_result({"status": "error", "message": "Запуск бота отменён."})
            raise
        except Exception as exc:
            log.error("operation=webhook_setup bot=%s error_type=%s", name, type(exc).__name__)
            if not ready.done():
                ready.set_result(
                    {
                        "status": "error",
                        "message": "Не удалось настроить Telegram webhook. Проверьте HTTPS APPLICATION_URL и токен.",
                    }
                )
        finally:
            self.webhook_secrets.pop(name, None)
            self.dispatchers.pop(name, None)
            self.bots.pop(name, None)
            self.control_bots.pop(name, None)
            application = self.applications.pop(name, None)
            for task in (alerts, delivery):
                if task:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            await activity.close()
            if application:
                await application.conversations.redis.aclose()
            if bot:
                await bot.session.close()
            if control_bot:
                await control_bot.session.close()

    async def start(self, name):
        if name not in {"shop", "support"}:
            return {"status": "error", "message": "Неизвестный бот."}
        task = self.tasks.get(name)
        if task and not task.done():
            return {"status": "error", "message": "Бот уже запущен."}
        required = (
            (
                "telegram_bot_token",
                "telegram_bot_username",
                "admin_telegram_id",
                "remnawave_base_url",
                "remnawave_api_token",
            )
            if name == "shop"
            else ("support_bot_token", "support_group_id")
        )
        if not all(get_setting(key) for key in required):
            return {"status": "error", "message": "Не все обязательные настройки заполнены."}
        if urlsplit(get_settings().application_url).scheme != "https":
            return {
                "status": "error",
                "message": "Для Telegram webhook задайте публичный HTTPS адрес в APPLICATION_URL.",
            }
        try:
            from aiogram.utils.token import validate_token

            validate_token(get_setting(required[0]))
            if name == "support":
                int(get_setting("support_group_id"))
            else:
                for value in get_setting("admin_telegram_id").split(","):
                    int(value.strip())
        except Exception:
            return {"status": "error", "message": "Проверьте токен и Telegram ID."}
        if name == "shop":
            from shop_bot.core.asyncio import run_sync
            from shop_bot.port.context import current

            if runtime := current():
                try:
                    await run_sync(runtime.configure)
                except Exception as error:
                    from shop_bot.port.settings import startup_reason

                    log.error(
                        "operation=configure_customer_runtime error_type=%s reason=%s",
                        type(error).__name__,
                        startup_reason(error),
                    )
                    return {
                        "status": "error",
                        "message": "Проверьте настройки бота, Remnawave и подключение к хранилищу.",
                    }
        ready = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(
            self._serve_webhook(name, ready), name=name + "-telegram-webhook"
        )
        self.tasks[name] = task
        result = await ready
        if result["status"] != "success":
            await asyncio.gather(task, return_exceptions=True)
            self.tasks.pop(name, None)
        return result

    async def stop(self, name):
        task = self.tasks.get(name)
        if task and not task.done():
            bot = self.control_bots.get(name)
            if bot:
                try:
                    removed = await bot.delete_webhook(drop_pending_updates=False)
                    if not removed:
                        raise RuntimeError("telegram_webhook_removal_failed")
                except Exception as error:
                    log.error(
                        "operation=webhook_delete bot=%s error_type=%s", name, type(error).__name__
                    )
                    return {
                        "status": "error",
                        "message": "Не удалось отключить webhook в Telegram. Бот оставлен запущенным.",
                    }
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if task and task.done():
            self.tasks.pop(name, None)
        return {"status": "success", "message": "Webhook бота остановлен."}

    async def _feed_update(self, name, payload):
        from aiogram.types import Update

        bot, dp = self.bots.get(name), self.dispatchers.get(name)
        if bot is None or dp is None:
            raise RuntimeError("bot_not_running")
        update = Update.model_validate(payload, context={"bot": bot})
        await dp.feed_update(bot, update)

    def receive_webhook(self, name, payload, supplied_secret):
        if name not in {"shop", "support"}:
            return 404
        expected = self.webhook_secrets.get(name)
        if not expected or not hmac.compare_digest(expected, supplied_secret or ""):
            return 403
        if not self._loop or not self._loop.is_running():
            return 503
        future = asyncio.run_coroutine_threadsafe(self._feed_update(name, payload), self._loop)
        try:
            future.result(timeout=30)
        except TimeoutError:
            future.cancel()
            log.error("operation=telegram_webhook bot=%s error=timeout", name)
            return 503
        except Exception as error:
            log.error("operation=telegram_webhook bot=%s error_type=%s", name, type(error).__name__)
            return 503
        return 200

    def _command(self, action, name):
        if not self._loop or not self._loop.is_running():
            return {"status": "error", "message": "Цикл событий недоступен."}
        future = asyncio.run_coroutine_threadsafe(action(name), self._loop)
        try:
            return future.result(timeout=30)
        except TimeoutError:
            return {"status": "error", "message": "Операция ещё выполняется. Обновите страницу."}

    def start_shop_bot(self):
        return self._command(self.start, "shop")

    def start_support_bot(self):
        return self._command(self.start, "support")

    def stop_shop_bot(self):
        return self._command(self.stop, "shop")

    def stop_support_bot(self):
        return self._command(self.stop, "support")

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
