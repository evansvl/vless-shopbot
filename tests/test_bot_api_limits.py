"""Every fake Telegram session refuses what real Telegram refuses (`tests/bot_api_limits.py`)."""

from __future__ import annotations

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageCaption, SendMessage, SendPhoto
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from core.test_app import FakeSession

TOKEN = "42:" + "A" * 35


def keyboard(*buttons):
    return InlineKeyboardMarkup(inline_keyboard=[[button] for button in buttons])


def button(text="Ок", data="m:token"):
    return InlineKeyboardButton(text=text, callback_data=data)


async def send(method):
    bot = Bot(TOKEN, session=FakeSession())
    try:
        return await bot(method)
    finally:
        await bot.session.close()


@pytest.mark.parametrize(
    "method",
    [
        SendMessage(chat_id=1, text="я" * 4096),
        SendMessage(chat_id=1, text="<b>" + "&lt;" * 4096 + "</b>", parse_mode="HTML"),
        SendMessage(chat_id=1, text="x", reply_markup=keyboard(*[button()] * 100)),
        SendMessage(chat_id=1, text="x", reply_markup=keyboard(button(data="я" * 32))),
        SendPhoto(chat_id=1, photo="file-id", caption="я" * 1024),
    ],
    ids=["text 4096", "html 4096 after entities", "100 buttons", "64 bytes", "caption 1024"],
)
async def test_the_limits_themselves_pass(method):
    await send(method)


@pytest.mark.parametrize(
    ("method", "description"),
    [
        (SendMessage(chat_id=1, text="я" * 4097), "message is too long"),
        (SendMessage(chat_id=1, text="😀" * 2049, parse_mode="HTML"), "message is too long"),
        (SendPhoto(chat_id=1, photo="file-id", caption="я" * 1025), "caption is too long"),
        (
            EditMessageCaption(chat_id=1, message_id=1, caption="<i>" + "я" * 1025 + "</i>"),
            "caption is too long",
        ),
        (
            SendMessage(chat_id=1, text="x", reply_markup=keyboard(*[button()] * 101)),
            "reply markup is too long",
        ),
        (
            SendMessage(chat_id=1, text="x", reply_markup=keyboard(button(text=""))),
            "Text must be non-empty",
        ),
        (
            SendMessage(chat_id=1, text="x", reply_markup=keyboard(button(data="я" * 33))),
            "BUTTON_DATA_INVALID",
        ),
    ],
    ids=["text", "utf-16", "caption", "edited caption", "buttons", "empty button", "data"],
)
async def test_over_a_limit_telegram_refuses_the_request(method, description):
    with pytest.raises(TelegramBadRequest, match=description):
        await send(method)
