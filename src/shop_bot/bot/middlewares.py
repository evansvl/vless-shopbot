import asyncio
import logging

from aiogram import BaseMiddleware, types
from aiogram.exceptions import TelegramBadRequest

from shop_bot.core.exceptions import ServiceError
from shop_bot.db.repositories import get_user

log = logging.getLogger(__name__)


class ActivityMiddleware(BaseMiddleware):
    def __init__(self):
        self.tasks = set()

    async def __call__(self, handler, event, data):
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            return await handler(event, data)
        finally:
            self.tasks.discard(task)

    async def close(self):
        if self.tasks:
            _, pending = await asyncio.wait(list(self.tasks), timeout=10)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)


class SafetyMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = get_user(event.from_user.id) if event.from_user else None
        if user and user["is_banned"]:
            text = "Вы заблокированы и не можете использовать этого бота."
        else:
            try:
                return await handler(event, data)
            except TelegramBadRequest as exc:
                if "message is not modified" in exc.message:
                    return
                log.warning(
                    "operation=telegram telegram_id=%s error_type=%s",
                    event.from_user.id,
                    type(exc).__name__,
                )
                text = "Не удалось выполнить действие. Попробуйте /start."
            except ServiceError as exc:
                text = str(exc)
            except Exception as exc:
                log.error(
                    "operation=bot telegram_id=%s error_type=%s",
                    event.from_user.id,
                    type(exc).__name__,
                )
                text = "Произошла ошибка. Попробуйте позже или обратитесь в поддержку."
        if isinstance(event, types.CallbackQuery):
            await event.message.answer(text)
        else:
            await event.answer(text)
