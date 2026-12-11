"""Fake Telegram for bot tests: a recording session, updates and a button finder.

Moved from `tests/port_reference` (`test_presentation.py`, `test_dispatcher.py`) in row 3.8, so the
tests that use them outlive the old app's tests.
"""

from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageText,
    SendMessage,
    SendRichMessage,
    SetWebhook,
)
from aiogram.types import Message, Update

TOKEN = "700001:" + "x" * 35


class FakeSession(BaseSession):
    def __init__(self, fail_html=False, fail_rich=False):
        super().__init__()
        self.calls = []
        self.fail_html = fail_html
        self.fail_rich = fail_rich

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        if False:
            yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, SetWebhook):
            return True
        if self.fail_rich and (
            isinstance(method, SendRichMessage)
            or isinstance(method, EditMessageText)
            and method.rich_message is not None
        ):
            raise TelegramBadRequest(method=method, message="rich message format is unsupported")
        if (
            self.fail_html
            and isinstance(method, (SendMessage, EditMessageText))
            and method.parse_mode
        ):
            raise TelegramBadRequest(method=method, message="can't parse entities")
        return Message.model_validate(
            {
                "message_id": len(self.calls),
                "date": 1791384304,
                "chat": {"id": method.chat_id, "type": "private"},
                "text": getattr(method, "text", ""),
            },
            context={"bot": bot},
        )


def message_update(uid=101, text="/start"):
    return Update.model_validate(
        {
            "update_id": 1,
            "message": {
                "message_id": 10,
                "date": 1791384304,
                "chat": {"id": uid, "type": "private"},
                "from": {"id": uid, "is_bot": False, "first_name": "Тест"},
                "text": text,
            },
        }
    )


def callback_update(data, uid=101):
    return Update.model_validate(
        {
            "update_id": 2,
            "callback_query": {
                "id": "cb-synthetic",
                "from": {"id": uid, "is_bot": False, "first_name": "Тест"},
                "chat_instance": "synthetic",
                "data": data,
                "message": {
                    "message_id": 1,
                    "date": 1791384304,
                    "chat": {"id": uid, "type": "private"},
                    "text": "Меню",
                },
            },
        }
    )


def find_button(session, label):
    for call in reversed(session.calls):
        if getattr(call, "reply_markup", None):
            for row in call.reply_markup.inline_keyboard:
                for button in row:
                    if label in button.text:
                        return button.callback_data
    raise AssertionError(f"Кнопка не найдена: {label}")
