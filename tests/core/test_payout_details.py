"""Format checks and hints of payout details (spec 4.14, row 3.11); fake numbers only."""

import pytest

from vless_shopbot_core.errors import InvalidInput
from vless_shopbot_core.payout_details import BANK_HINT_LIMIT, payout_hint

CARD = "4111 1111 1111 1111"  # a Luhn-valid test number, not a real card


def test_card_and_sbp_hints_show_only_the_last_digits():
    assert payout_hint("card", CARD) == "•••• 1111"
    assert payout_hint("sbp", "+7 900 000-00-01 Пример Банк") == "Пример Банк, •••• 0001"


def test_a_long_bank_name_is_cut_in_the_hint():
    bank = "Очень длинное название примерного банка для проверки"
    hint = payout_hint("sbp", f"+79000000001 {bank}")
    name = hint.split(", ••••")[0]
    assert len(name) == BANK_HINT_LIMIT and name.endswith("…")
    assert bank.startswith(name[:-1])


def test_a_wrong_card_is_refused():
    with pytest.raises(InvalidInput):
        payout_hint("card", "4111 1111 1111 1112")
