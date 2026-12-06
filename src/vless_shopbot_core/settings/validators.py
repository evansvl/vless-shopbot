"""Field types of the settings schema with Russian error messages (plan 5.2, 5.6).

Each check raises `PydanticCustomError(code, message)`: the message is shown to the owner as is,
so it is a short Russian sentence and never contains the entered value (secrets stay hidden).
Limits repeat the old checks in `shop_bot/services/settings.py`, so saved values stay valid.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, BeforeValidator, SecretStr
from pydantic_core import PydanticCustomError

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_CONTROL_MULTILINE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_BOT_TOKEN = re.compile(r"\d{5,}:[A-Za-z0-9_-]{30,}")
_WEBHOOK_SECRET = re.compile(r"[A-Za-z0-9]{32,256}")
_HOSTNAME = re.compile(r"[a-z0-9][a-z0-9.-]*")
_TEXT_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}")
_METHOD_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
BOT_CODE = re.compile(r"[b-df-hj-np-tv-xz0-9]{6}")  # spec 3.3 bots.code


def fail(code: str, message: str, **context: Any) -> PydanticCustomError:
    """Validation error with a ready Russian message; `field` in context names a nested leaf."""
    return PydanticCustomError(code, message, context or None)


# Input normalisation


def blank_to_none(value: object) -> object:
    if isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, SecretStr) and not value.get_secret_value().strip():
        return None
    return value


def split_words(value: object) -> object:
    """'1, 2 3' from a form field becomes ['1', '2', '3']."""
    if isinstance(value, str):
        return [part for part in re.split(r"[,\s]+", value) if part]
    return value


def split_lines(value: object) -> object:
    """Names with spaces are split by commas and line breaks only."""
    if isinstance(value, str):
        return [part.strip() for part in re.split(r"[,\n]+", value) if part.strip()]
    return value


def decimal_input(value: object) -> object:
    """Accepts '2,5' and '1 000' as typed in a Russian form."""
    if isinstance(value, str):
        return value.strip().replace(" ", "").replace(" ", "").replace(",", ".")
    return value


def split_numbers(value: object) -> object:
    """'10, 3, 1' becomes three numbers, while '2,5' stays one decimal number."""
    if isinstance(value, str):
        return [part for part in re.split(r"\s*;\s*|,\s+|\s+", value.strip()) if part]
    return value


def unique(values: list[Any]) -> list[Any]:
    return list(dict.fromkeys(values))


def optional(check: Callable[[Any], Any]) -> Callable[[Any], Any]:
    return lambda value: None if value is None else check(value)


# Text


def text(max_length: int, *, multiline: bool = False) -> Callable[[str], str]:
    pattern = _CONTROL_MULTILINE if multiline else _CONTROL

    def check(value: str) -> str:
        if len(value) > max_length:
            raise fail("text_too_long", f"Слишком длинно: не больше {max_length} символов.")
        if pattern.search(value):
            message = (
                "Уберите служебные символы."
                if multiline
                else "Уберите переносы строк и служебные символы."
            )
            raise fail("control_chars", message)
        return value

    return check


# Links


def _http_url(example: str) -> Callable[[str], str]:
    def check(value: str) -> str:
        value = value.strip()
        try:
            parts = urlsplit(value)
            parts.port  # noqa: B018  # raises on a malformed port
        except ValueError:
            parts = None
        if (
            parts is None
            or parts.scheme not in ("http", "https")
            or not parts.hostname
            or parts.username is not None
            or len(value) > 2048
            or any(char.isspace() for char in value)
        ):
            raise fail("url", f"Нужна ссылка с http:// или https://, например {example}.")
        return value

    return check


def http_url(example: str) -> Any:
    """Optional http(s) link; an empty field becomes None."""
    return Annotated[
        str | None, BeforeValidator(blank_to_none), AfterValidator(optional(_http_url(example)))
    ]


_CHANNEL_HOSTS = frozenset({"t.me", "www.t.me", "telegram.me", "www.telegram.me"})
_CHANNEL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
"""A public Telegram username: a letter first, then letters, digits and underscores."""


def tme_channel(url: str) -> str | None:
    """Public channel name from a t.me link, as the bot checks membership by @name.

    The one rule for the channel name (row 3.7): the core's channel gate, the standalone session
    guard and the old bot's snapshot all read it. Scheme and host are matched without regard to
    case (t.me and telegram.me, with or without www), the query and the fragment are ignored,
    and the name must be a public username. Invite links (`+…`, `joinchat/…`) give None.
    """
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme.lower() not in {"http", "https"}
        or parts.hostname not in _CHANNEL_HOSTS
        or parts.username is not None
        or parts.password is not None
        or port is not None
    ):
        return None
    name = parts.path.strip("/")
    return name if _CHANNEL_NAME.fullmatch(name) else None


# Numbers


def int_range(low: int, high: int, message: str) -> Callable[[int], int]:
    def check(value: int) -> int:
        if not low <= value <= high:
            raise fail("out_of_range", message)
        return value

    return check


def decimal_range(
    low: Decimal,
    high: Decimal,
    message: str,
    *,
    below_high: bool = False,
    places: int | None = None,
) -> Callable[[Decimal], Decimal]:
    def check(value: Decimal) -> Decimal:
        try:
            finite = value.is_finite()
        except InvalidOperation:
            finite = False
        if not finite or value < low or value > high or (below_high and value == high):
            raise fail("out_of_range", message)
        if places is not None and value.as_tuple().exponent < -places:
            raise fail("too_precise", f"Не больше {places} знаков после запятой.")
        return value

    return check


def percent(message: str, *, high: int = 100, below_high: bool = False) -> Any:
    return Annotated[
        Decimal,
        BeforeValidator(decimal_input),
        AfterValidator(decimal_range(Decimal(0), Decimal(high), message, below_high=below_high)),
    ]


# Secrets


def _secret(pattern: re.Pattern[str] | None, message: str) -> Callable[[SecretStr], SecretStr]:
    def check(value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip()
        if any(not 32 <= ord(char) <= 126 for char in raw):
            raise fail("secret_chars", "Ключ должен состоять из латинских букв, цифр и знаков.")
        if pattern is not None and not pattern.fullmatch(raw):
            raise fail("secret_format", message)
        return SecretStr(raw)

    return check


def secret(pattern: re.Pattern[str] | None = None, message: str = "") -> Any:
    """Optional secret; an empty field becomes None and never shows up in the form."""
    return Annotated[
        SecretStr | None,
        BeforeValidator(blank_to_none),
        AfterValidator(optional(_secret(pattern, message))),
    ]


BotToken = secret(
    _BOT_TOKEN, "Это не похоже на токен бота. Возьмите токен в @BotFather командой /newbot."
)
WebhookSecret = secret(
    _WEBHOOK_SECRET, "Секрет вебхука: от 32 до 256 латинских букв и цифр, без других знаков."
)
PlainSecret = secret()


def _password(value: SecretStr) -> SecretStr:
    raw = value.get_secret_value()
    if len(raw) < 12:
        raise fail("password_short", "Пароль должен быть не короче 12 символов.")
    return value


Password = Annotated[
    SecretStr | None, BeforeValidator(blank_to_none), AfterValidator(optional(_password))
]


# Identifiers and lists


def _telegram_id(value: int) -> int:
    if not 0 < value < 2**63:
        raise fail("telegram_id", "Telegram ID это положительное число, например 123456789.")
    return value


TelegramId = Annotated[int, AfterValidator(_telegram_id)]

_TELEGRAM_ID = re.compile(r"0*[1-9][0-9]{0,18}")
"""A positive number; leading zeros are accepted, as the old start did, and dropped by int()."""
ADMIN_IDS_MESSAGE = (
    "Укажите Telegram ID администраторов числами больше нуля через запятую, "
    "например 123456789, 987654321."
)


def admin_id_items(value: object) -> tuple[tuple[int, ...], int]:
    """The valid admin IDs of a value, in order and without repeats, and how many items failed.

    The one rule (row 3.7): items are separated by commas, each a positive number below 2**63.
    The settings screen and the start refuse a value with a bad item; the live admin check
    keeps the valid ones, as the old bot did.
    """
    items = value if isinstance(value, (list, tuple)) else str(value or "").split(",")
    valid: list[int] = []
    bad = 0
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        if _TELEGRAM_ID.fullmatch(text) and int(text) < 2**63:
            if int(text) not in valid:
                valid.append(int(text))
        else:
            bad += 1
    return tuple(valid), bad


def admin_ids_list(value: object) -> object:
    """Form or env input of the admin IDs: a list, or a refusal naming the rule."""
    if isinstance(value, (str, list, tuple)):
        valid, bad = admin_id_items(value)
        if bad:
            raise fail("admin_ids", ADMIN_IDS_MESSAGE)
        return list(valid)
    return value


def _hostname(value: str) -> str:
    value = value.strip().lower()
    if not _HOSTNAME.fullmatch(value) or ".." in value or len(value) > 253:
        raise fail("hostname", "Нужно имя хоста без https:// и пути, например sub.example.com.")
    return value


Hostname = Annotated[str, AfterValidator(_hostname)]


def _bot_code(value: str) -> str:
    if not BOT_CODE.fullmatch(value):
        raise fail("bot_code", "ID бота: 6 строчных латинских согласных и цифр.")
    return value


BotCode = Annotated[str | None, BeforeValidator(blank_to_none), AfterValidator(optional(_bot_code))]


def _timezone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (ValueError, KeyError, OSError):
        raise fail("timezone", "Нет такого часового пояса. Пример: Europe/Moscow.") from None
    return value


Timezone = Annotated[str, AfterValidator(_timezone)]


def _text_key(value: str) -> str:
    if not _TEXT_KEY.fullmatch(value):
        raise fail("text_key", "Ключ текста: строчные латинские буквы, цифры и подчёркивание.")
    return value


TextKey = Annotated[str, AfterValidator(_text_key)]


def _method_id(value: str) -> str:
    if not _METHOD_ID.fullmatch(value):
        raise fail("method_id", "Способ оплаты указан неверно.")
    return value


MethodId = Annotated[str, AfterValidator(_method_id)]
