"""Device rules of spec 3.3 in the engine (`vless_shopbot_infrastructure.device_pricing`).

Pure functions: the devices a purchase or renewal may ask for, the devices a tariff change
keeps, the price of devices for the rest of a running term and the price of a paid segment with
another number of devices. Amounts are made up.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.device_pricing import (
    DEVICE_LIMIT,
    carried_devices,
    catalog_basis,
    catalog_month_price,
    chosen_devices,
    device_ceiling,
    midterm_device_charge,
    product_value,
    revalued_basis,
    tier_change,
    valued_basis,
)

DAY = 86400
T0 = datetime(2026, 12, 1, tzinfo=UTC)


def tariff(id_, included, extra=None, tier=0, price="199.00"):
    return SimpleNamespace(
        id=id_,
        price=Decimal(price),
        included_devices=included,
        extra_device_price=Decimal(extra) if extra is not None else None,
        tier_level=tier,
    )


BASE = tariff("base", 3, "50.00")
PLUS = tariff("plus", 5, "50.00", tier=1, price="299.00")
SOLO = tariff("solo", 4, None, tier=1, price="249.00")


def test_a_purchase_asks_for_included_up_to_the_ceiling():
    assert device_ceiling(BASE) == DEVICE_LIMIT and device_ceiling(SOLO) == 4
    assert chosen_devices(BASE, 3) == 3 and chosen_devices(BASE, 100) == 100
    for wrong in (2, 101, "5", None):
        with pytest.raises(DomainError) as refused:
            chosen_devices(BASE, wrong)
        assert refused.value.code == "devices_invalid"
    with pytest.raises(DomainError):
        chosen_devices(SOLO, 5)  # no extra devices on sale


def test_a_change_keeps_the_extra_devices_the_new_tariff_sells():
    assert carried_devices(BASE, PLUS, 5) == 7  # 2 extra devices go along
    assert carried_devices(PLUS, BASE, 5) == 3  # none extra on the old tariff
    assert carried_devices(BASE, SOLO, 5) == 4  # the new one sells none
    assert carried_devices(BASE, PLUS, 99) == DEVICE_LIMIT  # the general limit


@pytest.mark.parametrize(
    ("unit", "count", "days", "rubles"),
    [
        ("50.00", 2, 20, "67.00"),  # 66.67 rounds up to the ruble
        ("25.00", 1, 15, "13.00"),  # 12.50 too
        ("50.00", 1, 30, "50.00"),  # an exact ruble stays
        ("50.00", 1, 60, "100.00"),  # prepaid renewals count: 60 days is two months
        ("50.00", 3, 0, "0.00"),  # nothing left, nothing to pay
    ],
)
def test_devices_for_the_rest_of_the_term(unit, count, days, rubles):
    assert midterm_device_charge(Decimal(unit), count, days * DAY) == Decimal(rubles)


def test_a_fraction_of_a_day_counts():
    assert midterm_device_charge(Decimal("50.00"), 1, 12 * 3600) == Decimal("1.00")  # 0.83


BASIS = {
    "currency": "RUB",
    "period_days": 30,
    "months": 1,
    "products": {"base": "299.00", "plus": "299.00"},  # priced with 5 devices
    "plan_products": {"base": "199.00", "plus": "299.00", "solo": "249.00"},
    "device_price_factor": "1",
    "device_terms": {
        "base": {"included": 3, "price": "50.00", "rules": []},
        "plus": {"included": 5, "price": "50.00", "rules": []},
        "solo": {"included": 4, "price": None, "rules": []},
    },
}


def test_the_price_of_a_segment_with_other_devices():
    assert product_value(BASIS, "base", 5, 5) == Decimal("299.00")
    assert product_value(BASIS, "plus", 5, 7) == Decimal("399.00")
    assert product_value(BASIS, "base", 5, 3) == Decimal("199.00")  # the plan price
    assert product_value(BASIS, "solo", 5, 4) == Decimal("249.00")
    assert product_value(BASIS, "solo", 5, 6) is None  # solo sells no extra devices
    old = {key: value for key, value in BASIS.items() if key != "plan_products"}
    assert product_value(old, "base", 5, 3) == Decimal("199.00")  # from the device price
    assert product_value(old, "solo", 5, 4) is None  # an old basis cannot tell
    moved = revalued_basis(BASIS, 5, 7)
    assert moved["products"] == {"base": "399.00", "plus": "399.00"}  # solo cannot have 7
    assert product_value(moved, "solo", 7, 4) == Decimal("249.00")  # still by its plan price


def segment(id_, product, devices, starts, days, basis=BASIS, kind="paid"):
    return SimpleNamespace(
        id=id_,
        product_id=product,
        devices=devices,
        starts_at=starts,
        ends_at=starts + timedelta(days=days),
        price_basis=basis,
        kind=kind,
        order_id=None,
    )


def test_an_upgrade_pays_every_remaining_segment_and_a_downgrade_stretches_them():
    moment = T0 + timedelta(days=10)
    active = segment("a", "base", 5, T0, 30)
    prepaid = segment("b", "base", 5, T0 + timedelta(days=30), 30)
    known = {"base": BASE, "plus": PLUS}
    exact, changes = tier_change([active, prepaid], active, moment, PLUS, known, "upgrade")
    # 100 ₽ a month more for 20 days of the current period and all 30 of the prepaid one
    assert exact.quantize(Decimal("0.01")) == Decimal("166.67")
    assert [(c["product_id"], c["devices"]) for c in changes] == [("plus", 7), ("plus", 7)]
    assert changes[1]["starts_at"] == prepaid.starts_at and changes[1]["ends_at"] == prepaid.ends_at

    plus_active = segment("a", "plus", 5, T0, 30)
    plus_prepaid = segment("b", "plus", 5, T0 + timedelta(days=30), 30)
    known = {"base": BASE, "plus": PLUS}
    exact, changes = tier_change(
        [plus_active, plus_prepaid], plus_active, moment, BASE, known, "downgrade"
    )
    assert exact == 0
    first = int(20 * DAY * Decimal("299") / Decimal("199"))
    second = int(30 * DAY * Decimal("299") / Decimal("199"))
    assert changes[0]["ends_at"] == moment + timedelta(seconds=first)
    assert changes[1]["starts_at"] == changes[0]["ends_at"]
    assert changes[1]["ends_at"] == changes[0]["ends_at"] + timedelta(seconds=second)
    assert [c["devices"] for c in changes] == [3, 3]


def test_gift_time_is_upgraded_at_the_current_prices():
    moment = T0 + timedelta(days=10)
    active = segment("a", "base", 5, T0, 30)
    gift = segment("g", "base", 5, T0 + timedelta(days=30), 365, basis={}, kind="owner_gift")
    known = {"base": BASE, "plus": PLUS}
    exact, changes = tier_change([active, gift], active, moment, PLUS, known, "upgrade")
    # 100 ₽ a month more either way: base with 2 extra devices 299 ₽, plus with them 399 ₽
    assert exact == Decimal(100) * 20 / 30 + Decimal(100) * 365 / 30
    assert [(c["product_id"], c["devices"]) for c in changes] == [("plus", 7), ("plus", 7)]


def test_an_upgrade_never_costs_less_than_nothing():
    """A cheaper target costs nothing; the gift moves to it with a price basis."""
    moment = T0 + timedelta(days=10)
    active = segment("a", "base", 5, T0, 30)
    gift = segment("g", "base", 5, T0 + timedelta(days=30), 7, basis={}, kind="promo_gift")
    known = {"base": BASE, "solo": SOLO}
    exact, changes = tier_change([active, gift], active, moment, SOLO, known, "upgrade")
    assert exact == 0  # solo with 4 devices is worth less than base with 5
    assert [(c["product_id"], c["devices"]) for c in changes] == [("solo", 4), ("solo", 4)]
    assert changes[1]["gift"] and valued_basis(changes[1]["basis"])  # valued from now on


def test_a_segment_without_comparable_prices_is_refused():
    moment = T0 + timedelta(days=10)
    unknown = segment("a", "base", 5, T0, 30, basis={"products": {}})
    with pytest.raises(DomainError) as refused:
        tier_change([unknown], unknown, moment, PLUS, {"base": BASE}, "upgrade")
    assert refused.value.code == "valuation_unknown"


def paid_basis(devices):
    """The basis a 30-day purchase with `devices` devices records (no discounts)."""
    return catalog_basis([BASE, PLUS], BASE, devices) | {"source": "purchase"}


def remaining_value(segments, moment):
    """What the time left is worth at the prices each segment is valued at."""
    total = Decimal(0)
    for item in segments:
        rest = Decimal(max(0, int((item.ends_at - max(moment, item.starts_at)).total_seconds())))
        basis = item.price_basis
        if item.kind == "paid" or valued_basis(basis):
            month = product_value(basis, item.product_id, item.devices, item.devices)
            total += rest * month / (basis["period_days"] * DAY)
        else:
            known = {"base": BASE, "plus": PLUS}[item.product_id]
            total += rest * catalog_month_price(known, item.devices) / (30 * DAY)
    return total


def applied(segments, entries):
    by_id = {item.id: item for item in segments}
    return [
        SimpleNamespace(
            id=entry["segment_id"],
            product_id=entry["product_id"],
            devices=entry["devices"],
            starts_at=entry["starts_at"],
            ends_at=entry["ends_at"],
            price_basis=entry.get("basis", by_id[entry["segment_id"]].price_basis),
            kind=by_id[entry["segment_id"]].kind,
            order_id=None,
        )
        for entry in entries
    ]


# Twice the examples of the profile (tests/levels.py): 200 in `ci`, more in `money`.
@settings(max_examples=2 * settings.default.max_examples, deadline=None)
@given(
    devices=st.integers(min_value=3, max_value=8),
    elapsed=st.integers(min_value=0, max_value=29 * DAY - 1),
    later=st.lists(
        st.tuples(st.sampled_from(["paid", "owner_gift", "promo_gift"]), st.integers(1, 400)),
        max_size=4,
    ),
)
# Decimal rounding once put the value back 1e-25 above the bound
@example(devices=4, elapsed=1297698, later=[])
def test_an_upgrade_then_a_downgrade_keeps_the_value_left(devices, elapsed, later):
    """Spec 4.4: what is paid for an upgrade comes back as time after a downgrade."""
    active = segment("s0", "base", devices, T0, 30, basis=paid_basis(devices))
    segments, starts = [active], active.ends_at
    for index, (kind, days) in enumerate(later, start=1):
        paid = kind == "paid"
        days = 30 if paid else days
        basis = paid_basis(devices) if paid else {}
        segments.append(segment(f"s{index}", "base", devices, starts, days, basis, kind))
        starts += timedelta(days=days)
    moment = T0 + timedelta(seconds=elapsed)
    known = {"base": BASE, "plus": PLUS}
    before = remaining_value(segments, moment)
    paid, entries = tier_change(segments, active, moment, PLUS, known, "upgrade")
    upgraded = applied(segments, entries)
    assert remaining_value(upgraded, moment) == pytest.approx(before + paid, abs=Decimal("0.01"))
    _, entries = tier_change(upgraded, upgraded[0], moment, BASE, known, "downgrade")
    back = applied(upgraded, entries)
    assert [item.devices for item in back] == [devices] * len(back)
    # each segment loses under a second to the floor of its stretched length
    slack = Decimal(len(back)) * catalog_month_price(PLUS, devices + 2) / (30 * DAY)
    # the sums above round at 28 significant digits; a real overpayment is at least a kopeck
    rounding = Decimal("1e-20")
    assert before + paid - slack <= remaining_value(back, moment) <= before + paid + rounding
