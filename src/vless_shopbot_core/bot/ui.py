"""Look of the customer screens: the helpers of `look` and the navigation row.

Styles follow the current bot: "Назад" and "Главное меню" are `danger`.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..look import ICONS, card, days_left, label, moment_in, plural
from ..models import Button

if TYPE_CHECKING:
    from ..middleware import ButtonStyle, UpdateContext

__all__ = ["ICONS", "card", "days_left", "label", "moment", "moment_in", "nav_row", "plural"]


def nav_row(ctx: UpdateContext, back: str = "main", **back_data: Any) -> list[Button]:
    """«⬅️ Назад» to `back` and «🏠 Главное меню», both red, under a section screen."""
    style: ButtonStyle = "danger"
    return [
        ctx.button(label("back", ctx.texts("button_back")), back, style=style, **back_data),
        ctx.button(label("main", ctx.texts("button_main")), "main", style=style),
    ]


def moment(ctx: UpdateContext, value: datetime) -> str:
    """Date and time in the shop's time zone: «04.12.2026 15:00 МСК»."""
    return moment_in(ctx.settings.appearance.timezone, value)
