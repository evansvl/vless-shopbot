"""Look of the core's messages, without aiogram: emoji, cards, money and dates.

Texts carry no emoji (`texts` module docstring): a message adds them from `ICONS`, which keeps
the Unicode emoji of the current bot (`sunrise_bot.theme.ICONS`), so the screens look as they
do today. The screens (`bot.ui`, `bot.info`) and the messages rendered outside an update
(`render`) share these helpers; `render` must import without aiogram (test_core_boundary).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from types import MappingProxyType
from zoneinfo import ZoneInfo

from .texts import Html, html_escape

__all__ = [
    "EXTRA_ICONS",
    "ICONS",
    "card",
    "days_left",
    "label",
    "moment_in",
    "plural",
    "rub",
    "section",
]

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
        # main balance (row 3.10)
        "balance": "👛",
        "topup": "➕",
        # referral program and withdrawal (row 3.11)
        "referral_balance": "💰",
        "referral_accounts": "🏦",
        "payout": "🏦",
        "withdraw": "💸",
        "withdraw_cancel": "✖️",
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
        "balance_heading": "👛",
        "history_heading": "📊",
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
        "quote_balance": "👛",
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


EXTRA_ICONS = {
    "subscription": "🎫",
    "promo_continue": "▶️",
    "promo_claim": "🎟",
    "profile_id": "🆔",
    "profile_email": "✉️",
    "profile_bonus": "💎",
    "promo_code": "🔖",
    "promo_reward": "🎁",
    "referral_reward": "🏆",
    "referral_count": "👫",
    "referral_link": "📨",
}
"""Emoji of today's theme (`sunrise_bot.theme.ICONS`) that `ui.ICONS` does not have yet."""


def section(icon: str, title: str, value: object) -> str:
    """`🆔 <b>Аккаунт: </b>value`; `title` is rendered HTML, `value` is escaped unless `Html`."""
    shown = value if isinstance(value, Html) else html_escape(value)
    return f"{EXTRA_ICONS.get(icon) or ICONS[icon]} <b>{title}: </b>{shown}"


def rub(kop: int) -> str:
    """`1 234,50 ₽` from kopecks, as today's bot shows money."""
    whole, cents = divmod(abs(kop), 100)
    sign = "-" if kop < 0 else ""
    return f"{sign}{whole:,}".replace(",", " ") + f",{cents:02d} ₽"


def stars(count: int) -> str:
    """`100 000 ⭐`: digits grouped as `rub` groups them."""
    return f"{count:,}".replace(",", " ") + " ⭐"


def moment_in(name: str, value: datetime) -> str:
    """Date and time in the time zone `name`: «04.12.2026 15:00 МСК»."""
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
