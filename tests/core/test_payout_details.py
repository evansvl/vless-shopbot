"""Format checks and hints of payout details (spec 3.3, 4.14, row 3.11); fake numbers only."""

import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from vless_shopbot_core.errors import InvalidInput
from vless_shopbot_core.payout_details import BANK_LIMIT, payout_hint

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


_DIGIT_RUN = re.compile(r"\d{5,}")
_noise = st.text(st.characters(codec="utf-8"), max_size=40)
_digits = st.text(st.sampled_from("0123456789 -²١"), min_size=1, max_size=30)
_details = st.one_of(
    _noise,
    _digits,
    st.builds(lambda p, b: f"+7 {p} {b}", _digits, _noise),
    st.builds(lambda b, d: f"+79000000001 {b} {d}", _noise, _digits),
    st.builds(lambda d: f"T{d}", _noise),
)


@given(method=st.sampled_from(METHODS), details=_details)
def test_no_hint_carries_five_digits_in_a_row(method, details):
    """Spec 3.3: only the bank and the last 4 digits are kept in clear."""
    try:
        hint = payout_hint(method, details)
    except InvalidInput:
        return
    assert not _DIGIT_RUN.search(hint), hint
    assert not _DIGIT_RUN.search(hint.replace(" ", "").replace("-", "")), hint
