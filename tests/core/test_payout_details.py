"""Format checks and hints of payout details (spec 3.3, 4.14, row 3.11); fake numbers only."""

import unicodedata

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from vless_shopbot_core.errors import InvalidInput
from vless_shopbot_core.payout_details import BANK_LIMIT, _luhn, payout_hint

CARD = "4111 1111 1111 1111"  # a Luhn-valid test number, not a real card
METHODS = ("card", "sbp", "usdt_trc20", "ton")


def test_card_and_sbp_hints_show_only_the_last_digits():
    assert payout_hint("card", CARD) == "•••• 1111"
    assert payout_hint("sbp", "+7 900 000-00-01 Пример Банк") == "Пример Банк, •••• 0001"
    assert payout_hint("sbp", "+79000000001 Альфа-Банк") == "Альфа-Банк, •••• 0001"
    assert payout_hint("sbp", "+79000000001 Пример Банк Ко.") == "Пример Банк Ко., •••• 0001"


@pytest.mark.parametrize(
    "bank",
    [
        "Пример 4111111111111111",  # a card number after the bank
        "Пример 12",
        "Пример <b>",
        "Пример & Ко",
        "Пример, Иванов",
        "Пример_Банк",
        "...",
        "Пример " + "Б" * 40,  # longer than a bank name
    ],
)
def test_an_sbp_bank_with_anything_but_a_name_is_refused(bank):
    with pytest.raises(InvalidInput):
        payout_hint("sbp", f"+79000000001 {bank}")


def test_the_longest_bank_name_is_taken_whole():
    bank = "Б" * BANK_LIMIT
    assert payout_hint("sbp", f"+79000000001 {bank}") == f"{bank}, •••• 0001"


def test_a_wrong_card_is_refused():
    with pytest.raises(InvalidInput):
        payout_hint("card", "4111 1111 1111 1112")


@pytest.mark.parametrize(
    "details",
    ["411111111111111²", "4111 1111 1111 111١", "٤١١١١١١١١١١١١١١١", "+7٩٠٠٠٠٠٠٠٠١ Пример"],
)
def test_digits_other_than_ascii_are_refused(details):
    for method in METHODS:
        with pytest.raises(InvalidInput):
            payout_hint(method, details)


def _numeric_run(hint: str) -> int:
    """The longest run of characters Unicode counts as numbers (Nd, Nl, No: «4», «²», «①», «Ⅻ»),
    with spaces, hyphens and dots between them ignored."""
    longest = run = 0
    for char in hint:
        if unicodedata.category(char).startswith("N"):
            run += 1
            longest = max(longest, run)
        elif char not in " -.":
            run = 0
    return longest


def _with_luhn(body: str) -> str:
    for check in "0123456789":
        if _luhn(body + check):
            return body + check
    raise AssertionError("a Luhn check digit always exists")


_numbers = st.characters(categories=("Nd", "Nl", "No"))
_noise = st.text(st.characters(codec="utf-8"), max_size=40)
_digits = st.text(st.sampled_from("0123456789 -²١"), min_size=1, max_size=30)
_bank = st.text(
    st.one_of(st.characters(categories=("L",)), _numbers, st.sampled_from(" .-")),
    min_size=1,
    max_size=40,
)
_card = st.builds(_with_luhn, st.text(st.sampled_from("0123456789"), min_size=15, max_size=18))
_base58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_details = st.one_of(
    _noise,
    _digits,
    _card,
    st.builds(lambda p, b: f"+7 {p} {b}", _digits, _noise),
    st.builds(lambda b, d: f"+79000000001 {b} {d}", _noise, _digits),
    st.builds(lambda b: f"+7 900 000-00-01 {b}", _bank),
    st.builds(lambda d: f"T{d}", _noise),
    st.builds(lambda d: f"T{d}", st.text(st.sampled_from(_base58), min_size=33, max_size=33)),
    st.text(st.sampled_from("0123456789abcdefABCDEF_-"), min_size=48, max_size=48),
)


@example(method="sbp", details="+7 999 123-45-67 Сбер ²²⁰²²⁰⁰²¹²³⁴⁵⁶⁷⁸")
@example(method="sbp", details="+7 999 123-45-67 Сбер ①②③④⑤⑥")
@example(method="sbp", details="+7 999 123-45-67 Банк ⅫⅫⅫⅫⅫ")
@given(method=st.sampled_from(METHODS), details=_details)
def test_no_hint_carries_five_digits_in_a_row(method, details):
    """Spec 3.3: only the bank and the last 4 digits are kept in clear, in any script of digits."""
    try:
        hint = payout_hint(method, details)
    except InvalidInput:
        return
    assert _numeric_run(hint) <= 4, hint
