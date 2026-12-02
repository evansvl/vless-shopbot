"""Conversation state of one user in one bot: menu buttons and awaited input (plan 3.2-3.4, spec 8.2).

The state lives in an aiogram `BaseStorage`: its `StorageKey` already holds the Telegram bot id,
the chat and the user, so every bot has its own dialog with the same person. Tests use
`MemoryStorage`, standalone a Redis storage whose keys start with the bot id (plan 6.1), hosted
the `fsm_states` table (spec 3.4). The core keeps no dialog state in process memory.

Callback data of a button is one of two kinds (plan 3.4):

- `m:<token>`: a menu button. The token is short and random; the action and its data are kept
  in the conversation state for `MENU_TTL` seconds. A token of another user, another bot or an
  expired menu is simply unknown.
- `a:<action>:<id>` or `a:<action>`: a stable button in a message not sent in reply to an
  update ("Продлить" in a reminder, "Проверить оплату"). It lives as long as the message;
  `OnStable` checks that `id` belongs to the user of the update before the handler (spec 8.2).
  Old reminders carry `notice:renew:<id>`, `notice:subscriptions` and `notice:main`; they are
  read as `a:renew:<id>`, `a:subscriptions` and `a:main`.

Screens route menu buttons with `OnAction` and stable buttons with `OnStable`; both answer the
button before the handler runs. A button no screen takes gets the stale-menu screen.

`Conversation` is the view of the state for one update: the middleware loads it once before the
handlers and saves it once after them, so a screen changes it with plain synchronous calls.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from aiogram.filters import Filter

from .errors import NotFound

if TYPE_CHECKING:
    from aiogram.fsm.context import FSMContext

    from .middleware import UpdateContext
    from .ports import Clock

__all__ = [
    "MAX_MENU",
    "MENU_TTL",
    "Action",
    "Conversation",
    "Expecting",
    "OnAction",
    "OnStable",
    "stable_callback",
]

MENU_TTL = 900
"""Seconds a menu button and an awaited input stay valid, as in the old bot (plan 6.1)."""
MAX_MENU = 100
"""Menu buttons kept per user and bot; the oldest are dropped first."""
STATE_KEY = "shop"
"""Key of the core's state inside the storage data; other routers may keep their own keys."""
VERSION = 1

_NAME = re.compile(r"[a-z][a-z0-9_.]{0,31}")
_STABLE_ID = re.compile(r"[A-Za-z0-9_-]{1,36}")
_OLD_ID = re.compile(r"[A-Za-z0-9_-]{1,50}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{16}")
CALLBACK_LIMIT = 64


@dataclass(frozen=True)
class Action:
    """What a pressed button asks for: its name and the data the screen stored with it."""

    name: str
    data: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    stable: bool = False
    """True for `a:<action>[:<id>]`: `data` is `{"id": id}` or empty; `OnStable` checks the id."""


# Buttons of reminders and payment notices sent by the old bot (`sunrise_infrastructure.
# notifications`) stay in chats after the update; they open the same stable actions.
_OLD_NOTICES = {"notice:subscriptions": "subscriptions", "notice:main": "main"}
_OLD_RENEW = "notice:renew:"


def stable_callback(action: str, id: str | None = None) -> str:
    """Callback data `a:<action>:<id>` (or `a:<action>`) of a stable button (plan 3.4)."""
    if not _NAME.fullmatch(action) or (id is not None and not _STABLE_ID.fullmatch(id)):
        raise ValueError(
            f"stable button needs an action name and a short id, got {action!r}, {id!r}"
        )
    data = f"a:{action}" if id is None else f"a:{action}:{id}"
    if len(data.encode()) > CALLBACK_LIMIT:
        raise ValueError("callback data is longer than 64 bytes")
    return data


def parse_stable(data: str) -> Action | None:
    """The action of `a:<action>[:<id>]` or of an old `notice:*` button; None for anything else."""
    if data in _OLD_NOTICES:
        return Action(_OLD_NOTICES[data], stable=True)
    if data.startswith(_OLD_RENEW):
        id = data.removeprefix(_OLD_RENEW)
        return (
            Action("renew", MappingProxyType({"id": id}), True) if _OLD_ID.fullmatch(id) else None
        )
    kind, _, rest = data.partition(":")
    name, separator, id = rest.partition(":")
    if kind != "a" or not _NAME.fullmatch(name):
        return None
    if not separator:
        return Action(name, stable=True)
    if not _STABLE_ID.fullmatch(id):
        return None
    return Action(name, MappingProxyType({"id": id}), stable=True)


class Conversation:
    """The state of one user in one bot for the duration of one update.

    Menu buttons and the awaited input are saved separately: a menu token may already be in a
    sent message, so it is kept even when the update fails; the awaited input is kept only when
    the update is done, so that a repeat of a failed update starts from the same input.
    """

    def __init__(self, state: FSMContext | None, clock: Clock, *, ttl: int = MENU_TTL):
        """`state` is None for updates without a chat (`pre_checkout_query`): nothing is kept."""
        self._state = state
        self._clock = clock
        self._ttl = ttl
        self._menu: dict[str, dict[str, Any]] = {}
        self._input: dict[str, Any] | None = None
        self._loaded_input: dict[str, Any] | None = None
        self._menu_dirty = False
        self._input_dirty = False

    @property
    def persistent(self) -> bool:
        """Whether changes survive this update."""
        return self._state is not None

    async def load(self) -> None:
        """Reads the state; expired entries and a state of another version are dropped."""
        raw = await self._state.get_data() if self._state is not None else {}
        stored = raw.get(STATE_KEY)
        now = self._now()
        if not isinstance(stored, Mapping) or stored.get("v") != VERSION:
            self._menu_dirty = stored is not None
            return
        menu = stored.get("menu")
        menu = menu if isinstance(menu, Mapping) else {}
        self._menu = {
            token: dict(entry)
            for token, entry in menu.items()
            if _valid_entry(entry, now) and _TOKEN.fullmatch(str(token))
        }
        awaited = stored.get("input")
        if _valid_entry(awaited, now, key="n"):
            self._input = dict(awaited)
        self._loaded_input = self._input
        self._menu_dirty = len(self._menu) != len(menu)
        self._input_dirty = awaited is not None and self._input is None

    async def save(self, *, keep_input: bool = True) -> None:
        """Writes the state back if this update changed it.

        `keep_input=False` (the update failed) writes the menu buttons but leaves the awaited
        input as it was loaded.
        """
        if self._state is None or not (self._menu_dirty or (keep_input and self._input_dirty)):
            return
        menu = dict(sorted(self._menu.items(), key=lambda item: item[1]["x"])[-MAX_MENU:])
        awaited = self._input if keep_input else self._loaded_input
        await self._state.update_data({STATE_KEY: {"v": VERSION, "menu": menu, "input": awaited}})
        self._menu_dirty = False
        if keep_input:
            self._input_dirty = False

    # Menu buttons

    def menu_callback(self, action: str, data: Mapping[str, Any] | None = None) -> str:
        """Callback data `m:<token>` for a menu button with this action and JSON-safe data."""
        if not _NAME.fullmatch(action):
            raise ValueError(f"action name {action!r} is not valid")
        payload = dict(data or {})
        json.dumps(payload, allow_nan=False)  # TypeError or ValueError now, not on save
        token = secrets.token_urlsafe(12)
        self._menu[token] = {"a": action, "d": payload, "x": self._now() + self._ttl}
        self._menu_dirty = True
        return "m:" + token

    def action_for(self, callback_data: str | None) -> Action | None:
        """The action of a pressed button; None for an unknown, expired or foreign button."""
        if not callback_data:
            return None
        if not callback_data.startswith("m:"):
            return parse_stable(callback_data)
        entry = self._menu.get(callback_data[2:])
        if entry is None:
            return None
        return Action(entry["a"], MappingProxyType(dict(entry["d"])))

    # Awaited input

    @property
    def expecting(self) -> str | None:
        """Name of the text input the bot waits for, for example "promo_code"."""
        return self._input["n"] if self._input else None

    @property
    def draft(self) -> Mapping[str, Any]:
        """Data kept with the awaited input."""
        return MappingProxyType(dict(self._input["d"])) if self._input else MappingProxyType({})

    def expect(self, name: str, **draft: Any) -> None:
        """Waits for the next text message of the user as input `name`."""
        if not _NAME.fullmatch(name):
            raise ValueError(f"input name {name!r} is not valid")
        json.dumps(draft, allow_nan=False)
        self._input = {"n": name, "d": draft, "x": self._now() + self._ttl}
        self._input_dirty = True

    def finish(self) -> None:
        """Stops waiting for input."""
        if self._input is not None:
            self._input = None
            self._input_dirty = True

    def clear(self) -> None:
        """Forgets every menu button and the awaited input, for example on /start."""
        if self._menu:
            self._menu = {}
            self._menu_dirty = True
        self.finish()

    def _now(self) -> float:
        return self._clock.now().timestamp()


def _valid_entry(entry: Any, now: float, *, key: str = "a") -> bool:
    return (
        isinstance(entry, Mapping)
        and isinstance(entry.get(key), str)
        and isinstance(entry.get("d"), Mapping)
        and isinstance(entry.get("x"), int | float)
        and entry["x"] > now
    )


# Filters


class OnAction(Filter):
    """Matches a menu button (`m:<token>`) with one of these actions.

    The button is answered as soon as it matches, before the handler does slow work; a screen
    that answers with a text or an alert itself passes `answers=True` and calls `ctx.answer`.
    """

    def __init__(self, *names: str, answers: bool = False):
        self.names = frozenset(names)
        self.answers = answers

    async def __call__(
        self, event: Any, action: Action | None = None, ctx: UpdateContext | None = None
    ) -> bool:
        if action is None or action.stable or action.name not in self.names:
            return False
        if ctx is not None and not self.answers:
            await ctx.answer()
        return True


Owner = Literal["subscription", "payment"]


class OnStable(Filter):
    """Matches a stable button (`a:<action>[:<id>]`, old `notice:*`) after checking its id.

    `owner` names what the id is: "subscription" is checked with `Subscriptions.get`, "payment"
    with `Payments.for_payer`, both for the customer of the update (spec 8.2). The checked record
    reaches the handler as `subject`. An id of another user, or a missing one, gives `NotFound`
    (the "not found" screen); a button without an id matches only with `owner=None`.
    """

    def __init__(self, *names: str, owner: Owner | None = None, answers: bool = False):
        self.names = frozenset(names)
        self.owner = owner
        self.answers = answers

    async def __call__(
        self, event: Any, action: Action | None = None, ctx: UpdateContext | None = None
    ) -> bool | dict[str, Any]:
        if action is None or not action.stable or action.name not in self.names or ctx is None:
            return False
        id = action.data.get("id")
        if (self.owner is None) != (id is None):
            return False
        if not self.answers:
            await ctx.answer()
        if self.owner is None:
            return True
        subject = await _owned(ctx, self.owner, id)
        if subject is None:
            raise NotFound()
        return {"subject": subject}


async def _owned(ctx: UpdateContext, owner: Owner, id: str) -> Any:
    if ctx.customer is None or ctx.user is None:
        return None
    if owner == "subscription":
        return await ctx.backends.subscriptions.get(ctx.scope, ctx.customer.id, id)
    return await ctx.backends.payments.for_payer(ctx.scope, id, ctx.user.id)


class Expecting(Filter):
    """Matches a message while the bot waits for one of these inputs."""

    def __init__(self, *names: str):
        self.names = frozenset(names)

    async def __call__(self, event: Any, ctx: UpdateContext | None = None) -> bool:
        return ctx is not None and ctx.conversation.expecting in self.names
