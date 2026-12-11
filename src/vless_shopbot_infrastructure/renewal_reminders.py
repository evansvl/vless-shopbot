"""Расписание и текст напоминаний о продлении подписки (по мотивам shipap 00705c1).

Расписание хранится в настройке ``renewal_reminders`` и не зависит от скидок:
``{"hours_before": [72, 24]}`` означает напоминания за 3 дня и за 1 день до окончания.
После окончания срока уходит ещё одно напоминание (в течение суток).
Неверное значение заменяется расписанием по умолчанию с предупреждением в журнале.
"""

import logging
from datetime import timedelta, timezone
from decimal import Decimal, InvalidOperation

SETTING_KEY = "renewal_reminders"
DEFAULT_HOURS_BEFORE = (72, 24)
MAX_HOURS_BEFORE = 720
MAX_STAGES = 10
EXPIRED_GRACE_SECONDS = 86400
# Moscow time as the bot shows it: UTC+3, no daylight saving since 2014.
MOSCOW = timezone(timedelta(hours=3), "MSK")

_logger = logging.getLogger(__name__)
_last_invalid = []


def reminder_schedule(value):
    """Validated hours before expiry, longest first; the default for a missing or invalid value."""
    if value is None:
        return DEFAULT_HOURS_BEFORE
    hours = value.get("hours_before") if isinstance(value, dict) else None
    if (
        isinstance(hours, list)
        and 1 <= len(hours) <= MAX_STAGES
        and all(type(item) is int and 1 <= item <= MAX_HOURS_BEFORE for item in hours)
        and len(set(hours)) == len(hours)
    ):
        return tuple(sorted(hours, reverse=True))
    if _last_invalid != [value]:
        # Logged once per distinct value: the scheduler reads the setting every pass.
        _last_invalid[:] = [value]
        _logger.warning(
            "renewal_reminders.hours_before is invalid, using the default %s", list(DEFAULT_HOURS_BEFORE)
        )
    return DEFAULT_HOURS_BEFORE


def stage_name(hours):
    # Whole days keep the historical names ("3d", "1d"), so earlier reminders still deduplicate.
    return f"{hours // 24}d" if hours % 24 == 0 else f"{hours}h"


def reminder_window(schedule):
    return timedelta(hours=max(schedule))


def reminder_stage(schedule, seconds):
    """Which reminder is due for ``seconds`` left; None outside every reminder window."""
    if seconds <= 0:
        return "expired" if seconds >= -EXPIRED_GRACE_SECONDS else None
    for hours in sorted(schedule):
        if seconds <= hours * 3600:
            return stage_name(hours)
    return None


def stage_is_current(schedule, stage, seconds):
    """A queued reminder is still true only inside its own stage of the current schedule."""
    return reminder_stage(schedule, seconds) == stage


def dedupe_key(sid, expiry, stage):
    # The expiry is part of the key: after a renewal every stage starts again for the new term.
    return f"expiry:{sid}:{expiry.isoformat()}:{stage}"


def moscow(value):
    # The core bot's date format (vless_shopbot_core.look.moment_in in Moscow time).
    return value.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M МСК")


def _money(total, currency):
    # The core bot's money format (vless_shopbot_core.look.rub): "1 234,50 ₽".
    try:
        amount = f"{Decimal(str(total)):,.2f}".replace(",", " ").replace(".", ",")
    except InvalidOperation:
        amount = str(total)
    return amount + (" ₽" if currency == "RUB" else f" {currency}")


def _format_percent(value):
    # The core bot's percent format (vless_shopbot_core.bot.info.percent_text).
    return format(Decimal(value).normalize(), "f").replace(".", ",")


def _days(count):
    if count % 10 == 1 and count % 100 != 11:
        return f"{count} день"
    if count % 10 in {2, 3, 4} and count % 100 not in {12, 13, 14}:
        return f"{count} дня"
    return f"{count} дней"


def _price_line(quote, discounted):
    return f"Продление на {_days(int(quote['period_days']))}: {_money(quote['total'], quote['currency'])}" + (
        " со скидкой." if discounted else "."
    )


def reminder_content(*, product_name, expiry, moment, quote=None, applied_percent=None):
    """Short title and plain body; paragraphs are separated by a blank line.

    ``applied_percent`` is the near-expiry percent the frozen quote actually applied (None: not
    applied), so the text never promises a discount the price lacks. The price is optional.
    Telegram adds emoji to the known line prefixes, e-mail renders the same text.
    """
    if (expiry - moment).total_seconds() <= 0:
        lines = [
            f"Тариф: {product_name}",
            "",
            f"Срок подписки закончился {moscow(expiry)}. Продлите подписку, чтобы снова подключиться к VPN.",
        ]
        if quote:
            lines.extend(["", _price_line(quote, False)])
        return "Подписка завершилась", "\n".join(lines)
    lines = [
        f"Тариф: {product_name}",
        "",
        f"Продлите подписку до {moscow(expiry)}, чтобы не потерять доступ к VPN.",
    ]
    if applied_percent is not None:
        lines.extend(["", f"Сейчас скидка на продление: {_format_percent(applied_percent)}%."])
    if quote:
        lines.extend(
            ([] if applied_percent is not None else [""]) + [_price_line(quote, applied_percent is not None)]
        )
    return "Срок подписки заканчивается", "\n".join(lines)


TELEGRAM_LINE_ICONS = (
    ("Тариф:", "subscription", "📁"),
    ("Продлите", "quote_expiry", "🕒"),
    ("Срок подписки закончился", "error_heading", "⚠️"),
    ("Сейчас скидка", "quote_discount", "🏷"),
    ("Продление на", "quote_price", "💵"),
)
