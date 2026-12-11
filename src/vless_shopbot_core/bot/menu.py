"""Main menu entries: the buttons of the main menu, contributed by the screen modules (spec 8.3).

The main menu (row 3.2, `start.py`) draws every entry of `ScreenDeps.menu` in `order`: the
first visible entry takes a row of its own, the rest go two per row, as in the old bot.
A module adds its entries in its `register`, so a section appears in the menu exactly when its
module is in the bot:

    def register(router: Router, deps: ScreenDeps) -> None:
        deps.menu.add(MenuEntry("support", SUPPORT, support_button))

Row 3.2 adds the sections of the current bot as defaults, so the menu matches the snapshots
before their rows land; the module that owns a section adds its own entry under the same key,
which takes the place of the default.

`button(ctx, facts)` returns the button, or None to hide it for this customer (a capability or
a setting is off). `facts` holds what the menu reads once per screen, so entries do not call
the ports themselves.

Orders of the built-in entries (row 3.2) and the places kept for the rows that add theirs:
`CATALOG` 10, `TRIAL` 20, `SUBSCRIPTIONS` 30, `PROFILE` 40, `BALANCE` 45 (row 3.10), `BONUSES` 50
(a referral section of row 3.11 may replace it by key), `PROMO` 60, `HELP` 70, `DOCUMENTS` 80
(row 3.12), `SUPPORT` 90 (row 3.6a).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..models import Button, Subscription, TrialOffer

if TYPE_CHECKING:
    from ..middleware import UpdateContext

__all__ = [
    "BALANCE",
    "BONUSES",
    "CATALOG",
    "DOCUMENTS",
    "HELP",
    "PROFILE",
    "PROMO",
    "SUBSCRIPTIONS",
    "SUPPORT",
    "TRIAL",
    "MainMenu",
    "MenuEntry",
    "MenuFacts",
]

CATALOG = 10
TRIAL = 20
SUBSCRIPTIONS = 30
PROFILE = 40
BALANCE = 45
BONUSES = 50
PROMO = 60
HELP = 70
DOCUMENTS = 80
SUPPORT = 90


@dataclass(frozen=True)
class MenuFacts:
    """What the main menu read for this customer once per screen."""

    capabilities: frozenset[str]
    subscriptions: tuple[Subscription, ...]
    trial: TrialOffer | None
    """The trial the customer can start now; None when the trial is off or used."""
    balance_kop: int = 0
    """The customer's main balance (spec 4.13): its section stays while money is left."""
    staff: bool = False
    """The user is staff of the shop by the app's `start.staff` option (row 3.7)."""


MenuButton = Callable[["UpdateContext", MenuFacts], Button | None]


@dataclass(frozen=True)
class MenuEntry:
    """One button of the main menu; `key` names it, `order` places it."""

    key: str
    order: int
    button: MenuButton


class MainMenu:
    """The entries of one app: built in `register` of the screen modules, read by the menu."""

    def __init__(self) -> None:
        self._entries: dict[str, MenuEntry] = {}
        self._defaults: set[str] = set()

    def add(self, entry: MenuEntry, *, replace: bool = False, default: bool = False) -> None:
        """Adds an entry. A `default` entry yields to any other entry with its key; a key taken
        by another module's own entry needs `replace=True`."""
        taken = entry.key in self._entries
        if default:
            if not taken:
                self._entries[entry.key] = entry
                self._defaults.add(entry.key)
            return
        if taken and not replace and entry.key not in self._defaults:
            raise ValueError(f"main menu entry {entry.key!r} is already added")
        self._entries[entry.key] = entry
        self._defaults.discard(entry.key)

    def __contains__(self, key: object) -> bool:
        return key in self._entries

    def __iter__(self) -> Iterator[MenuEntry]:
        return iter(sorted(self._entries.values(), key=lambda entry: entry.order))

    def rows(self, ctx: UpdateContext, facts: MenuFacts) -> list[list[Button]]:
        """Visible buttons: the first in a row of its own, the others two per row."""
        buttons = [b for entry in self if (b := entry.button(ctx, facts)) is not None]
        head, rest = buttons[:1], buttons[1:]
        return ([head] if head else []) + [rest[i : i + 2] for i in range(0, len(rest), 2)]
