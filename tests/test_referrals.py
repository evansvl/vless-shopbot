import pytest

from shop_bot.core.exceptions import ServiceError
from shop_bot.db.repositories import get_user, set_referral_balance
from shop_bot.services.referrals import request_withdrawal, resolve_withdrawal


def test_withdrawal_snapshot_replay_and_new_earnings(customer):
    set_referral_balance(customer, 150)
    assert request_withdrawal(customer, "details") == 150
    with pytest.raises(ServiceError):
        request_withdrawal(customer, "duplicate")
    set_referral_balance(customer, 200)
    assert resolve_withdrawal(customer, True) == 150
    assert get_user(customer)["referral_balance"] == 50
    with pytest.raises(ServiceError):
        resolve_withdrawal(customer, True)


def test_decline_keeps_balance(customer):
    set_referral_balance(customer, 150)
    request_withdrawal(customer, "details")
    resolve_withdrawal(customer, False)
    assert get_user(customer)["referral_balance"] == 150
