"""Format checks of payout details and the hint the bot shows instead of them (spec 4.14).

The details themselves are stored only encrypted (spec 3.3 payout_details); the hint is what
the bot and the owner see without decrypting: the bank and the last four digits, the start and
the end of a wallet address.
"""

from __future__ import annotations

import re

from .errors import InvalidInput
from .models import PayoutMethod

__all__ = ["BANK_HINT_LIMIT", "payout_hint"]

BANK_HINT_LIMIT = 32
"""Longest bank name in an SBP hint; a longer one is cut with «…» (the details stay whole)."""


def _luhn(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char) * (2 if index % 2 else 1)
        total += value - 9 if value > 9 else value
    return total % 10 == 0


def payout_hint(method: PayoutMethod, details: str) -> str:
    """Checks the details and returns the hint shown in the bot, or raises `InvalidInput`.

    The address of a wallet is checked by the format of its network before saving (spec 3.3).
    """
    text = " ".join(details.split())
    if method == "card":
        digits = re.sub(r"[ -]", "", text)
        if not (digits.isdigit() and 16 <= len(digits) <= 19 and _luhn(digits)):
            raise InvalidInput("Номер карты указан неверно.")
        return f"•••• {digits[-4:]}"
    if method == "sbp":
        match = re.fullmatch(r"(\+7[\d ()-]{10,16})\s+(\S.*)", text)
        phone = re.sub(r"\D", "", match.group(1)) if match else ""
        if match is None or len(phone) != 11:
            raise InvalidInput("Укажите телефон в формате +7 и банк.")
        bank = match.group(2)
        if len(bank) > BANK_HINT_LIMIT:
            bank = bank[: BANK_HINT_LIMIT - 1] + "…"
        return f"{bank}, •••• {phone[-4:]}"
    if method == "usdt_trc20":
        if not re.fullmatch(r"T[1-9A-HJ-NP-Za-km-z]{33}", text):
            raise InvalidInput("Адрес USDT TRC20 указан неверно.")
    elif method == "ton":
        if not re.fullmatch(r"[A-Za-z0-9_-]{48}|-?\d:[0-9a-fA-F]{64}", text):
            raise InvalidInput("Адрес TON указан неверно.")
    else:
        raise InvalidInput("Такого способа вывода нет.")
    return f"{text[:4]}…{text[-4:]}"
