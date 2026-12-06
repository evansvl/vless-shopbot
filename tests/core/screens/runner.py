"""Plays a snapshot scenario against the core `ShopApp` and records it like tests/snapshots.

`open_world` seeds a backend (`fixture.seed`), puts `ShopApp` with a fake Telegram session over
its ports and `play` feeds the steps:

- `("send", text)`: a private message of the customer;
- `("press", label)`: the button whose label contains `label` on the last screen with buttons;
- `("repeat", label)`: the same on any earlier screen (a second tap of an old button);
- `("callback", data)`: raw callback data, for example a reminder's `notice:renew:<id>`;
- `("do", action)`: `await action(world)` between updates, for example "the order is paid".

The label `MERCHANT` presses the shop's first link method by its title, which differs by
backend: «Банковская карта» on memory, the provider's name on standalone.

Every Bot API request of a step is recorded in the shape of tests/snapshots/README.md. A menu
button `m:<token>` is shown as `<action> <token N>` with its data read back from the
conversation state; the comparator ignores both, they are recorded for reading only.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import count
from typing import Any

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import (
    AnswerCallbackQuery,
    AnswerPreCheckoutQuery,
    DeleteMessage,
    EditMessageText,
    GetMe,
    SendInvoice,
    SendMessage,
    SendPhoto,
    TelegramMethod,
)
from aiogram.types import InlineKeyboardMarkup, Message, User

from vless_shopbot_core.app import ShopApp, ShopContext, StaticResolver
from vless_shopbot_core.bot import Register
from vless_shopbot_core.conversations import STATE_KEY
from vless_shopbot_core.texts import TEXTS

from .fixture import BOT_USERNAME, BRAND, FIRST_NAME, UID, Fixture, ScreenBackend, Seeded, seed

DATE = 1791384304
RANDOM_FIELDS = {"key"}
MERCHANT = "<merchant>"
ERROR_TITLE = TEXTS["error_title"].default

Action = Callable[["World"], Awaitable[None]]
Step = tuple[str, Any]


class RecordingSession(BaseSession):
    """Answers Bot API requests without the network and keeps them with their message ids."""

    def __init__(self, bot_id: int):
        super().__init__()
        self.bot_id = bot_id
        self.calls: list[TelegramMethod[Any]] = []
        self.message_ids: list[int | None] = []
        self._ids = count(1001)
        self.fail_delete: str | BaseException | None = None
        """When set, `deleteMessage` fails with this Bot API description (row 3.11), or raises
        this exception as it is (a session guard's `PermissionError`, row 3.7)."""

    async def close(self) -> None:
        pass

    async def stream_content(self, *args: Any, **kwargs: Any):  # pragma: no cover
        if False:
            yield b""

    async def make_request(self, bot: Bot, method: TelegramMethod[Any], timeout=None) -> Any:
        self.calls.append(method)
        if isinstance(method, GetMe):
            self.message_ids.append(None)
            return User(id=self.bot_id, is_bot=True, first_name=BRAND, username=BOT_USERNAME)
        if isinstance(method, DeleteMessage):
            self.message_ids.append(None)
            if isinstance(self.fail_delete, BaseException):
                raise self.fail_delete
            if self.fail_delete is not None:
                raise TelegramBadRequest(method=method, message=self.fail_delete)
            return True
        if isinstance(method, (AnswerCallbackQuery, AnswerPreCheckoutQuery)):
            self.message_ids.append(None)
            return True
        if isinstance(method, EditMessageText) and method.message_id is not None:
            message_id = method.message_id
        else:
            message_id = next(self._ids)
        self.message_ids.append(message_id)
        return Message.model_validate(
            {
                "message_id": message_id,
                "date": DATE,
                "chat": {"id": getattr(method, "chat_id", UID), "type": "private"},
                "text": getattr(method, "text", None) or "",
            },
            context={"bot": bot},
        )

    def find(self, label: str, *, last_screen: bool = True) -> tuple[str, int]:
        """Callback data and message id of the button with this label (as the old `find_token`)."""
        for call, message_id in zip(reversed(self.calls), reversed(self.message_ids)):
            markup = getattr(call, "reply_markup", None)
            if not isinstance(markup, InlineKeyboardMarkup):
                continue
            for row in markup.inline_keyboard:
                for button in row:
                    if label in button.text and button.callback_data:
                        return button.callback_data, message_id or 1
            if last_screen:
                raise AssertionError(f"button «{label}» is not on the last screen")
        raise AssertionError(f"button «{label}» not found")

    def last_message_id(self) -> int:
        return next((i for i in reversed(self.message_ids) if i is not None), 1)


@dataclass(eq=False)
class World:
    """One scenario run: the seeded shop, its backend and the app with a recording bot."""

    backend: ScreenBackend
    seeded: Seeded
    app: ShopApp
    bot: Bot
    session: RecordingSession
    tokens: dict[str, str] = field(default_factory=dict)
    update_ids: Iterator[int] = field(default_factory=lambda: count(1))

    @property
    def scope(self):
        return self.seeded.scope

    @property
    def harness(self):
        return self.backend.harness

    async def menu(self) -> dict[str, Any]:
        """Menu buttons in the conversation state: token -> {"a": action, "d": data}."""
        key = StorageKey(bot_id=self.bot.id, chat_id=UID, user_id=UID)
        state = (await self.app.storage.get_data(key)).get(STATE_KEY) or {}
        return dict(state.get("menu") or {})

    async def close(self) -> None:
        """Closes the app; the backend belongs to the caller (a fixture closes it)."""
        await self.app.close()
        await self.bot.session.close()


async def open_world(
    backend: ScreenBackend, fixture: Fixture, screens: Sequence[Register] | None = None
) -> World:
    """Seeds the snapshot shop into `backend` and builds `ShopApp` over its ports.

    `screens` None means the real screens of `vless_shopbot_core.bot.SCREEN_MODULES`.
    """
    seeded = await seed(backend, fixture)
    scope = seeded.scope
    session = RecordingSession(scope.tg_bot_id)
    bot = Bot(f"{scope.tg_bot_id}:example-token", session=session)
    shop = ShopContext(scope, backend.harness.backends(scope))
    parts = getattr(backend, "app_parts", None)
    extra: dict[str, Any] = {}
    if screens is None and parts is not None:
        # The bot of that mode as it runs: standalone adds its menu entry, routers and options.
        built = parts(scope)
        screens = built.screens
        extra = {"extra_routers": built.extra_routers, "options": built.options}
    app = ShopApp(
        StaticResolver({scope.tg_bot_id: shop}),
        storage=MemoryStorage(),
        screens=screens,
        strict=True,
        **extra,
    )
    return World(backend, seeded, app, bot, session)


def _user() -> dict[str, Any]:
    return {"id": UID, "is_bot": False, "first_name": FIRST_NAME}


def message_update(world: World, text: str) -> dict[str, Any]:
    return {
        "update_id": next(world.update_ids),
        "message": {
            "message_id": world.session.last_message_id() + 1,
            "date": DATE,
            "chat": {"id": UID, "type": "private"},
            "from": _user(),
            "text": text,
        },
    }


def callback_update(world: World, data: str, message_id: int) -> dict[str, Any]:
    update_id = next(world.update_ids)
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb-{update_id}",
            "from": _user(),
            "chat_instance": "synthetic",
            "data": data,
            "message": {
                "message_id": message_id,
                "date": DATE,
                "chat": {"id": UID, "type": "private"},
                "text": "Меню",
            },
        },
    }


def normalize(value: Any) -> Any:
    """Sorted keys; random idempotency keys become a placeholder (as the old `normalize`)."""
    if isinstance(value, dict):
        return {
            key: "<random>" if key in RANDOM_FIELDS else normalize(value[key])
            for key in sorted(value)
        }
    if isinstance(value, (list, tuple)):
        return [normalize(item) for item in value]
    return value


def keyboard(world: World, markup: Any, menu: dict[str, Any]) -> list[list[dict]] | None:
    if not isinstance(markup, InlineKeyboardMarkup):
        return None
    rows = []
    for row in markup.inline_keyboard:
        cells = []
        for button in row:
            cell: dict[str, Any] = {"text": button.text}
            data = button.callback_data
            if data is not None:
                entry = menu.get(data[2:]) if data.startswith("m:") else None
                if data.startswith("m:"):
                    token = world.tokens.setdefault(data, f"<token {len(world.tokens) + 1}>")
                    action = entry["a"] if entry else "<unknown>"
                    cell["callback"] = f"{action} {token}"
                    cell["data"] = normalize(dict(entry["d"])) if entry else None
                else:
                    cell["callback"] = data
            elif button.url is not None:
                cell["url"] = button.url
            elif button.copy_text is not None:
                cell["copy_text"] = button.copy_text.text
            elif button.web_app is not None:
                cell["web_app"] = button.web_app.url
            if button.style:
                cell["style"] = button.style
            if button.icon_custom_emoji_id:
                cell["icon_custom_emoji_id"] = button.icon_custom_emoji_id
            cells.append(cell)
        rows.append(cells)
    return rows


def record(world: World, method: Any, menu: dict[str, Any]) -> dict[str, Any]:
    """One Bot API request in the snapshot shape."""
    if isinstance(method, (SendMessage, EditMessageText)):
        return {
            "method": "edit" if isinstance(method, EditMessageText) else "send",
            "parse_mode": method.parse_mode,
            "text": method.text,
            "keyboard": keyboard(world, method.reply_markup, menu),
        }
    if isinstance(method, SendPhoto):
        return {
            "method": "photo",
            "filename": getattr(method.photo, "filename", None),
            "caption": method.caption,
            "keyboard": keyboard(world, method.reply_markup, menu),
        }
    if isinstance(method, SendInvoice):
        return {
            "method": "invoice",
            "title": method.title,
            "description": method.description,
            "payload": method.payload,
            "currency": method.currency,
            "prices": [[price.label, price.amount] for price in method.prices],
            "provider_token": method.provider_token,
            "keyboard": [
                [{"text": b.text, **({"pay": True} if b.pay else {"url": b.url})} for b in row]
                for row in method.reply_markup.inline_keyboard
            ]
            if method.reply_markup
            else None,
        }
    if isinstance(method, AnswerCallbackQuery):
        return {"method": "answer_callback", "text": method.text}
    if isinstance(method, GetMe):
        return {"method": "get_me"}
    return {"method": type(method).__name__}


class _Failures(logging.Handler):
    """Keeps the permanent errors the middleware turns into the generic error screen."""

    def __init__(self) -> None:
        super().__init__(logging.ERROR)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def text(self) -> str:
        formatter = logging.Formatter("%(message)s")
        return "\n".join(
            formatter.format(r)
            + ("\n" + formatter.formatException(r.exc_info) if r.exc_info else "")
            for r in self.records
        )


@contextmanager
def _capture_failures() -> Iterator[_Failures]:
    handler = _Failures()
    logger = logging.getLogger("vless_shopbot_core")
    logger.addHandler(handler)
    try:
        yield handler
    finally:
        logger.removeHandler(handler)


async def play(world: World, steps: Sequence[Step], *, errors: bool = False) -> list[dict]:
    """Runs the steps; returns the recorded steps of the snapshot file.

    Without `errors` an error screen (`error_title`) fails the run with the logged cause.
    """
    recorded: list[dict] = []
    for kind, value in steps:
        if kind == "do":
            await value(world)
            recorded.append({"step": f"do: {value.__name__}", "calls": []})
            continue
        start = len(world.session.calls)
        if kind == "send":
            update = message_update(world, value)
        elif kind in ("press", "repeat"):
            if value == MERCHANT:
                ports = world.harness.backends(world.scope)
                value = (await ports.merchant.methods(world.scope))[0].title
            data, message_id = world.session.find(value, last_screen=kind == "press")
            update = callback_update(world, data, message_id)
        elif kind == "callback":
            update = callback_update(world, value, world.session.last_message_id())
        else:
            raise ValueError(f"unknown step kind {kind!r}")
        with _capture_failures() as failures:
            await world.app.feed(world.bot, update)
        menu = await world.menu()
        calls = [record(world, method, menu) for method in world.session.calls[start:]]
        if not errors:
            for call in calls:
                if ERROR_TITLE in (call.get("text") or ""):
                    raise AssertionError(
                        f"step «{kind}: {value}» showed the error screen:\n{call['text']}\n"
                        f"{failures.text()}"
                    )
        recorded.append({"step": f"{kind}: {value}", "calls": calls})
    return recorded


async def run_scenario(
    backend: ScreenBackend,
    name: str,
    fixture: Fixture,
    steps: Sequence[Step],
    *,
    errors: bool = False,
    screens: Sequence[Register] | None = None,
) -> tuple[dict, World]:
    """Seeds, plays and closes; returns the recording `{"scenario", "steps"}` and the world."""
    world = await open_world(backend, fixture, screens)
    try:
        steps_recorded = await play(world, steps, errors=errors)
    finally:
        await world.close()
    return {"scenario": name, "steps": steps_recorded}, world
