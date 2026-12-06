"""Retain the website's optional channel requirement before customer actions."""

import re

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery


class Membership(BaseMiddleware):
    def __init__(self, application, settings):
        self.application, self.settings = application, settings

    async def __call__(self, handler, event, data):
        user = event.from_user
        message = event.message if isinstance(event, CallbackQuery) else event
        if not user or not message or message.chat.type != "private" or message.chat.id != user.id:
            return
        auth_callback = isinstance(event, CallbackQuery) and re.fullmatch(
            r"cabinet_login:approve:[A-Za-z0-9_-]{32,64}", event.data or ""
        )
        auth_start = not isinstance(event, CallbackQuery) and re.fullmatch(
            r"/start(?:@\w+)? web_[A-Za-z0-9_-]{32,64}",
            (getattr(event, "text", None) or "").strip(),
        )
        if auth_callback or auth_start:
            return await handler(event, data)
        from sunrise_infrastructure.staff_permissions import telegram_admin_ids

        if not self.settings.force_channel or user.id in telegram_admin_ids(self.settings):
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            await event.answer()
        text = "Подпишитесь на канал, чтобы пользоваться ботом."
        if self.settings.subscription_channel:
            # Only the check degrades; an error of the handler afterwards passes through.
            try:
                member = await self.application.bot.get_chat_member(
                    self.settings.subscription_channel, user.id
                )
            except (TelegramAPIError, PermissionError):
                # PermissionError: the session guard checks the channel stored now.
                member = None
                text = "Не удалось проверить подписку на канал. Попробуйте позже или обратитесь в поддержку."
            if member is not None and (
                member.status in {"member", "administrator", "creator"}
                or member.status == "restricted"
                and member.is_member
            ):
                return await handler(event, data)
        else:
            text = "Не удалось проверить подписку на канал. Обратитесь в поддержку."
        return await self.application.show(
            str(user.id),
            "Подписка на канал",
            text,
            [("Я подписался", "main", {})],
            back=None,
            url_buttons=[("Перейти в канал", self.settings.subscription_channel_url, "help")],
        )
