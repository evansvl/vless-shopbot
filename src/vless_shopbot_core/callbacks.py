"""Callback data of stable buttons, without aiogram (plan 3.4).

A stable button `a:<action>[:<id>]` keeps working in an old message; `conversations` parses it
and routes it, `render` puts it into messages sent outside an update.
"""

from __future__ import annotations

import re

__all__ = ["CALLBACK_LIMIT", "stable_callback"]

_NAME = re.compile(r"[a-z][a-z0-9_.]{0,31}")
_STABLE_ID = re.compile(r"[A-Za-z0-9_-]{1,36}")
CALLBACK_LIMIT = 64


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
