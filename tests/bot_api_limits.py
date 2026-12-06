"""Bot API limits that real Telegram enforces, checked on every request of every fake session.

`tests/conftest.py` wraps `BaseSession.__call__` with `check`, so a screen that real Telegram
would refuse fails the test the same way: `TelegramBadRequest` with Telegram's description.

- message text: at most 4096 characters after entity parsing (HTML unless `parse_mode` is
  plain), counted in UTF-16 code units as Telegram counts entity offsets;
- media caption: at most 1024 such characters;
- inline keyboard: at most 100 buttons, no button with empty text, `callback_data` of 1 to 64
  bytes.
"""

from __future__ import annotations

from html.parser import HTMLParser
from typing import Any

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import (
    EditMessageCaption,
    EditMessageText,
    SendAnimation,
    SendAudio,
    SendDocument,
    SendMessage,
    SendPhoto,
    SendVideo,
)
from aiogram.types import InlineKeyboardMarkup

TEXT_LIMIT, CAPTION_LIMIT, BUTTON_LIMIT, CALLBACK_DATA_LIMIT = 4096, 1024, 100, 64
CAPTIONED = (SendPhoto, SendVideo, SendDocument, SendAnimation, SendAudio, EditMessageCaption)


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.units = 0

    def handle_data(self, data: str) -> None:
        self.units += len(data.encode("utf-16-le")) // 2


def units(text: str, parse_mode: Any, entities: Any = None) -> int:
    """Characters of a text as Telegram counts them after parsing its entities."""
    plain = (
        entities
        or parse_mode is None
        or (isinstance(parse_mode, str) and parse_mode.upper() != "HTML")
    )
    if plain:
        return len(text.encode("utf-16-le")) // 2
    parser = _Text()
    parser.feed(text)
    parser.close()
    return parser.units


def _refuse(method: Any, description: str) -> None:
    raise TelegramBadRequest(method=method, message="Bad Request: " + description)


def check(method: Any) -> None:
    if isinstance(method, (SendMessage, EditMessageText)) and isinstance(method.text, str):
        if units(method.text, method.parse_mode, method.entities) > TEXT_LIMIT:
            _refuse(method, "message is too long")
    if isinstance(method, CAPTIONED) and isinstance(getattr(method, "caption", None), str):
        caption = method.caption
        if units(caption, method.parse_mode, getattr(method, "caption_entities", None)) > (
            CAPTION_LIMIT
        ):
            _refuse(method, "message caption is too long")
    markup = getattr(method, "reply_markup", None)
    if isinstance(markup, InlineKeyboardMarkup):
        buttons = [button for row in markup.inline_keyboard for button in row]
        if len(buttons) > BUTTON_LIMIT:
            _refuse(method, "reply markup is too long")
        for button in buttons:
            if not button.text:
                _refuse(method, "can't parse inline keyboard button: Text must be non-empty")
            data = button.callback_data
            if data is not None and not 1 <= len(data.encode()) <= CALLBACK_DATA_LIMIT:
                _refuse(method, "BUTTON_DATA_INVALID")
