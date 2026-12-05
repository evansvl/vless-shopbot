"""Exact RUB conversion for persistence and legacy-data backfill."""

from decimal import Decimal


def rub(amount_minor):
    return Decimal(amount_minor) / 100


def minor_units(value):
    amount = Decimal(str(value)).quantize(Decimal(".01")) * 100
    if not amount.is_finite() or not -(2**63) <= amount < 2**63:
        raise ValueError("Invalid monetary value")
    return int(amount)


def user_money(row):
    if row is None:
        return None
    values = dict(row)
    for name in ("total_spent", "referral_balance", "referral_balance_all"):
        values[name] = rub(values[name + "_minor"])
    return values
