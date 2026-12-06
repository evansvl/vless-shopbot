"""Telegram HTML of the admin views: every value from a customer is escaped (design 10).

Views build their text only through these helpers. `esc`, `field` and `code` escape what they
get; `card` and `lines` take only `Html` (already escaped) and refuse a plain `str`, so an
f-string with a customer value cannot reach Telegram HTML by mistake. Content a customer or the
owner wrote with formatting (a message, a broadcast) is shared content nodes, rendered by
`nodes_html`, which escapes the text inside each node.

From the shipap bot: `money` is `sunrise_bot/admin_flow.money`; the card layout is the old
`AdminFlow.show` (a bold title with the emoji of the section, an empty line, the body).
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal, InvalidOperation

from sunrise_core.telegram_content import render_classic
from vless_shopbot_core.texts import Html, html_escape

from .texts import ICONS, UNKNOWN_MONEY

__all__ = ["Html", "bold", "card", "code", "esc", "field", "icon_label", "lines", "money"]


def esc(value: object) -> Html:
    """A value as Telegram HTML text: `Html` passes, anything else is escaped."""
    return value if isinstance(value, Html) else Html(html_escape(value))


def code(value: object) -> Html:
    return Html(f"<code>{esc(value)}</code>")


def bold(value: object) -> Html:
    return Html(f"<b>{esc(value)}</b>")


def field(label: str, value: object) -> Html:
    """`Метка: значение`, both escaped (`Html` values pass as they are)."""
    return Html(f"{esc(label)}: {esc(value)}")


def _only_html(parts: Iterable[object]) -> list[Html]:
    checked = []
    for part in parts:
        if not isinstance(part, Html):
            raise TypeError("admin views take Html lines only: build them with esc() or field()")
        checked.append(part)
    return checked


def lines(*parts: Html) -> Html:
    """Lines joined by line breaks; each must be `Html`."""
    return Html("\n".join(_only_html(parts)))


def icon_label(icon: str, text: str) -> str:
    """A button or title label with the emoji of `icon` in front (plain text, not HTML)."""
    emoji = ICONS.get(icon, "")
    return f"{emoji} {text}" if emoji else text


def card(icon: str, title: str, body: Iterable[Html] = ()) -> Html:
    """A screen: the bold title with its emoji, an empty line, then the body lines."""
    heading = bold(icon_label(icon, title))
    rows = _only_html(body)
    return Html(heading + ("\n\n" + "\n".join(rows) if rows else ""))


def nodes_html(nodes: object) -> Html:
    """Shared content nodes (a message with formatting) as Telegram HTML, text escaped."""
    return Html(render_classic(nodes if isinstance(nodes, list) else []))


def money(value: object, currency: str = "RUB") -> str:
    """`1 234,50 RUB`, or «неизвестно» for a missing or broken amount (plain text)."""
    if value is None:
        return UNKNOWN_MONEY
    number = bounded(value)
    if number is None:
        return UNKNOWN_MONEY
    return f"{number:,.2f}".replace(",", " ").replace(".", ",") + " " + str(currency)


def bounded(value: object) -> Decimal | None:
    """A shown amount as `Decimal`, or None when it is missing, broken or out of any sane range.

    The range keeps formatting short: `format()` of `1e-999999999` or `1e999999999` would build
    a string of a gigabyte (review of 20dc7ff)."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value)
    if len(text) > 40:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if not number.is_finite() or number and not -12 <= number.adjusted() <= 15:
        return None
    return number
