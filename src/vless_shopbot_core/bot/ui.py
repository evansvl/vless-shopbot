"""Look of the customer screens: emoji of buttons and headings, the screen card, dates.

Texts carry no emoji (`texts` module docstring): a screen adds them from `ICONS`, which keeps
the Unicode emoji of the current bot (`sunrise_bot.theme.ICONS`), so the screens look as they
do today. Styles follow the current bot too: "Назад" and "Главное меню" are `danger`.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from ..models import Button

if TYPE_CHECKING:
    from ..middleware import ButtonStyle, UpdateContext

__all__ = ["ICONS", "card", "days_left", "label", "moment", "moment_in", "nav_row", "plural"]

ICONS: Mapping[str, str] = MappingProxyType(
    {
        # buttons
        "catalog": "🛍",
        "trial": "🛍",
        "subscriptions": "🗂",
        "profile": "👤",
        "bonuses": "🎁",
        "promo": "🏷",
        "help": "💬",
        "support": "💬",
        "documents": "📄",
        "terms": "📄",
        "policy": "🔒",
        "refund": "↩️",
        "accept_terms": "✅",
        "channel": "📢",
        "channel_check": "✅",
        "main": "🏠",
        "back": "⬅️",
        "connect": "🔌",
        "connection_qr": "🔳",
        "history": "💳",
        "renew": "🔄",
        "upgrade": "⬆️",
        "downgrade": "⬇️",
        "devices": "📱",
        "device_add": "🖥",
        "referral": "👥",
        # subscriptions, connection and devices (row 3.3)
        "subscription": "🎫",
        "purchase": "➕",
        "periods": "📦",
        "link": "🔗",
        "link_confirm": "🤝",
        "revoke": "🚫",
        "revoke_confirm": "🔓",
        "order": "🔎",
        "claim": "🧩",
        # catalog, renewal, tariff change and extra devices (row 3.4)
        "tariff": "📦",
        "period": "📆",
        "fewer": "➖",
        "more": "➕",
        "continue": "▶️",
        "without_bonus": "💵",
        "bonus_max": "🪙",
        "stars": "⭐",
        "checkout": "✔️",
        # order and payment (row 3.5)
        "check_payment": "🔄",
        "order_heading": "📑",
        # headings
        "menu_heading": "🌐",
        "legal_heading": "⚖️",
        "documents_heading": "📄",
        "channel_heading": "📢",
        "catalog_heading": "🛒",
        "subscription_heading": "🗃",
        "connect_heading": "🌐",
        "help_heading": "🛟",
        "profile_heading": "🪪",
        "bonuses_heading": "🎉",
        "referral_heading": "🤲",
        "promo_heading": "🎟",
        "error_heading": "⚠️",
        "success_heading": "☑️",
        "confirm_heading": "❔",
        "devices_heading": "💻",
        "link_heading": "🧩",
        "payment_sources_heading": "💸",
        "payment_method_heading": "🗃",
        "quote_heading": "🧾",
        # lines of a quote (row 3.4)
        "quote_target": "🎯",
        "quote_period": "⌛️",
        "quote_price": "💷",
        "quote_discount": "📉",
        "quote_bonus": "🪙",
        "quote_total": "💳",
        "quote_devices": "📲",
        "quote_expiry": "🕒",
        "quote_validity": "⏱",
        "quote_warning": "⚠️",
    }
)

_MOSCOW = "Europe/Moscow"


def label(key: str, text: str) -> str:
    """A button label with the emoji of `key` in front, as the current bot draws it."""
    emoji = ICONS.get(key, "")
    return f"{emoji} {text}" if emoji else text


def card(heading: str, title: str, body: str) -> str:
    """A screen: a bold title with the emoji of `heading`, an empty line and the body (HTML)."""
    return f"<b>{label(heading, title)}</b>\n\n{body}"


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


def moment_in(name: str, value: datetime) -> str:
    """`moment` in the time zone `name`, for messages rendered outside an update."""
    local = value.astimezone(ZoneInfo(name))
    zone = "МСК" if name == _MOSCOW else local.strftime("%Z")
    return f"{local:%d.%m.%Y %H:%M} {zone}"


def days_left(now: datetime, value: datetime) -> str:
    """«осталось 3 дня», «остался 1 день», «меньше суток» or «истекла» (the current bot's words)."""
    seconds = (value - now).total_seconds()
    if seconds <= 0:
        return "истекла"
    if seconds < 86_400:
        return "меньше суток"
    days = int(seconds // 86_400)
    verb = "остался" if days % 10 == 1 and days % 100 != 11 else "осталось"
    return f"{verb} {days} {plural(days, ('день', 'дня', 'дней'))}"


def plural(n: int, forms: tuple[str, str, str]) -> str:
    """The Russian form for `n`: 1 день, 2 дня, 5 дней, 11 дней, 21 день."""
    if n % 10 == 1 and n % 100 != 11:
        return forms[0]
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return forms[1]
    return forms[2]
