"""Remnawave panel username by the spec 5.4 rule (plan rows 1.5 and 10.6).

One subscription is one panel user. The name is the bot user's base plus the subscription number.
It is set when the subscription is created and never changes: the panel cannot rename a user.
Both implementations, standalone and hosted, call these functions.

Pure functions without I/O. The caller injects the "base is taken" check: the core does not know
where bot users are stored.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass

from .errors import Conflict

MAX_BASE_LEN = 32
MAX_TELEGRAM_BASE_LEN = 26
MAX_SUBSCRIPTION_SEQ = 999

# Bot ID: 6 characters from 20 lowercase consonants (no y) and digits (spec 3.3 bots.code).
BOT_CODE_RE = re.compile(r"[b-df-hj-np-tv-xz0-9]{6}")
# Panel limit for username (spec 5.4, contract 3.4.11).
PANEL_USERNAME_RE = re.compile(r"[a-zA-Z0-9_-]{3,36}")
# A base has no hyphen, so the `-<seq>` suffix never mixes with digits from an email.
BASE_RE = re.compile(rf"[a-z0-9_]{{3,{MAX_BASE_LEN}}}")

# `<BID>_tg_` is 10 characters, so an ID of at most 16 digits keeps the base within 26.
_TELEGRAM_ID_LIMIT = 10 ** (MAX_TELEGRAM_BASE_LEN - 10)
# A longer `local` only goes into the base truncated and hashed.
_MAX_PLAIN_LOCAL = 20


@dataclass(frozen=True)
class TelegramSignup:
    """The bot user first signed up through Telegram."""

    telegram_id: int


@dataclass(frozen=True)
class MailSignup:
    """The bot user first signed up by email (standalone only, spec 4.10)."""

    email: str


Signup = TelegramSignup | MailSignup


class PanelNameCollision(Exception):
    """All three email base candidates are taken, including the one with 8 hash characters.

    This is not a refusal shown to the user: the job stops with an alarm (spec 5.4, item 1).
    """

    def __init__(self, candidates: tuple[str, ...]):
        super().__init__("all panel name base candidates are taken: " + ", ".join(candidates))
        self.candidates = candidates


class SubscriptionSeqExhausted(Conflict):
    """Subscription numbers above 999 are not issued: the bot refuses a new subscription
    (spec 5.4, item 2)."""

    def __init__(
        self,
        message: str = "Новую подписку оформить нельзя: достигнут предел числа подписок.",
        code: str = "subscription_seq_exhausted",
    ):
        super().__init__(message, code)


def panel_name_base(bot_code: str, signup: Signup, is_taken: Callable[[str], bool]) -> str:
    """Panel name base of a bot user (spec 5.4, item 1).

    Computed once, at the user's first subscription, and stored in `rw_name_base`.
    `is_taken(base)` tells whether another user of this bot already holds the base. A Telegram
    base is always free because a Telegram ID is unique within a bot, so `is_taken` is not called.

    Email: the first free candidate of `<BID>_mail_<local>` (only when `local` has at most
    20 characters), `<BID>_mail_<local[:15]>_<h4>`, `<BID>_mail_<local[:11]>_<h8>`. When all are
    taken, `PanelNameCollision`.
    """
    _check_bot_code(bot_code)
    if isinstance(signup, TelegramSignup):
        return _telegram_base(bot_code, signup.telegram_id)
    if isinstance(signup, MailSignup):
        candidates = mail_base_candidates(bot_code, signup.email)
        for candidate in candidates:
            if not is_taken(candidate):
                return candidate
        raise PanelNameCollision(candidates)
    raise TypeError(f"unknown signup method: {signup!r}")


def mail_base_candidates(bot_code: str, email: str) -> tuple[str, ...]:
    """Email base candidates in the order they are tried (spec 5.4, item 1)."""
    _check_bot_code(bot_code)
    if not isinstance(email, str) or "@" not in email:
        raise ValueError("email must be a string containing @")
    if re.search(r"\s", email):
        # A name is permanent: unclean input must not be baked into it.
        raise ValueError(f"email must not contain whitespace: {email!r}")
    local = _normalize_local(email.rpartition("@")[0])
    digest = hashlib.sha256(email.lower().encode()).hexdigest()
    head = f"{bot_code}_mail_"
    plain = (head + local,) if len(local) <= _MAX_PLAIN_LOCAL else ()
    # A truncated `local` drops a trailing `_`; it never starts with `_`, so it never gets empty.
    return plain + (
        f"{head}{local[:15].rstrip('_')}_{digest[:4]}",
        f"{head}{local[:11].rstrip('_')}_{digest[:8]}",
    )


def panel_username(base: str, seq: int) -> str:
    """Panel username: the base plus the subscription number (spec 5.4, item 2).

    Subscription #1 has no suffix, the others get `-<seq>`. Numbers above 999 are not issued:
    `SubscriptionSeqExhausted`.
    """
    if not isinstance(base, str) or not BASE_RE.fullmatch(base):
        raise ValueError(f"panel name base does not follow spec 5.4: {base!r}")
    if type(seq) is not int or seq < 1:
        raise ValueError(f"subscription number must be an integer from 1: {seq!r}")
    if seq > MAX_SUBSCRIPTION_SEQ:
        raise SubscriptionSeqExhausted()
    # A valid base (3-32 chars, no hyphen) plus `-<seq>` (seq <= 999) always fits PANEL_USERNAME_RE.
    return base if seq == 1 else f"{base}-{seq}"


def _check_bot_code(bot_code: str) -> None:
    if not isinstance(bot_code, str) or not BOT_CODE_RE.fullmatch(bot_code):
        raise ValueError(f"bot ID does not follow spec 3.3: {bot_code!r}")


def _telegram_base(bot_code: str, telegram_id: int) -> str:
    if type(telegram_id) is not int or not 1 <= telegram_id < _TELEGRAM_ID_LIMIT:
        raise ValueError(f"Telegram ID out of range: {telegram_id!r}")
    return f"{bot_code}_tg_{telegram_id}"


def _normalize_local(local: str) -> str:
    """`local` to `[a-z0-9_]`: lowercase, anything else to `_`, runs collapsed, edges stripped."""
    value = re.sub(r"[^a-z0-9_]", "_", local.lower())
    return re.sub(r"_+", "_", value).strip("_") or "user"
