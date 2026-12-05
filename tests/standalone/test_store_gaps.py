"""The standalone gaps closed in stage 3 (plan 10.13 item 4, 10.14; spec 3.3, 4.4, 5.4).

Each gap end to end through the ports on Postgres: the quote, the payment (merchant link, the
main balance, or an order without an invoice when nothing is due), the settlement, then the
engine's segment boundaries; the panel side runs the production worker against a fake
Remnawave. Times are placed on the shop's clock so the amounts are exact. All data is made up.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import ROUND_CEILING, Decimal

import pytest
from sqlalchemy import select

from shop_bot.services import payments as payment_services
from sunrise_core.errors import DomainError
from sunrise_infrastructure.commerce import Commerce
from sunrise_infrastructure.db import Account, Product, Segment, Setting
from sunrise_infrastructure.db import Subscription as SubscriptionRow
from vless_shopbot_core.errors import Conflict, InvalidInput
from vless_shopbot_core.models import QuoteRequest, TopupRequest
from vless_shopbot_core.testing.contracts._support import customer, fact, key, open_payment

from .races import race
from .test_payments_methods import engine_methods
from .test_store_engine import _sub
from .test_store_new_link import _production_shop, _row

DAY = timedelta(days=1)
MONTH = 30 * 86400


def new(option="base:30", extra=0, method="merchant"):
    return QuoteRequest(purpose="new", option_id=option, extra_devices=extra, method=method)


def renew(sub_id, extra, option="base:30", method="merchant"):
    """A renewal; `extra` None keeps the subscription's extra devices."""
    return QuoteRequest(
        purpose="renew",
        option_id=option,
        subscription_id=sub_id,
        extra_devices=extra,
        method=method,
    )


def change(sub_id, tariff):
    return QuoteRequest(purpose="change", tariff_id=tariff, subscription_id=sub_id)


def lines(quote):
    return [(line.kind, line.amount_kop) for line in quote.lines]


async def pay(h, s, c, request):
    """Quote, pay by merchant link (nothing due: an order without an invoice), settle."""
    b = h.backends(s)
    quote = await b.catalog.quote(s, c.id, request)
    if quote.total_kop == 0:
        return quote, await b.payments.redeem(s, c.id, quote.id, key(s))
    payment = await open_payment(b, s, c, quote)
    return quote, await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))


def place(h, s, sub_id, started):
    """Moves the subscription's segments so that the first one starts at `started`."""
    with h.shop(s).db.transaction() as session:
        segments = list(
            session.scalars(
                select(Segment).where(Segment.subscription_id == sub_id).order_by(Segment.starts_at)
            )
        )
        shift = started - segments[0].starts_at
        for item in segments:
            item.starts_at += shift
            item.ends_at += shift
        session.get(SubscriptionRow, sub_id).expires_at += shift


def boundaries(h, s):
    Commerce(h.shop(s).db, local_test=True).apply_segment_boundaries()


def set_product(h, s, product_id, **values):
    with h.shop(s).db.transaction() as session:
        product = session.get(Product, product_id)
        for name, value in values.items():
            setattr(product, name, value)


def rubles_up(value: Decimal) -> int:
    """Kopecks of an amount rounded up to the ruble (spec 3.3, devices for the rest of a term)."""
    return int(value.to_integral_value(rounding=ROUND_CEILING)) * 100


def kopecks_up(value: Decimal) -> int:
    """Kopecks of an amount rounded up to the kopeck (the upgrade difference, spec 8.5)."""
    return int((value * 100).to_integral_value(rounding=ROUND_CEILING))


# (a) Extra devices in a new purchase


async def test_a_purchase_with_extra_devices(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    quote, settled = await pay(h, s, c, new(extra=2))
    assert lines(quote) == [("base", 19_900), ("devices", 10_000)]
    assert (quote.total_kop, quote.device_limit, quote.extra_devices) == (29_900, 5, 2)
    view = await b.subscriptions.get(s, c.id, settled.subscription_id)
    assert view is not None and (view.seq, view.device_limit, view.extra_devices) == (1, 5, 2)
    boundaries(h, s)
    sub, (segment,) = _sub(h, s, view.id)
    assert sub.devices_limit == segment.devices == 5


async def test_extra_devices_of_a_longer_period_and_the_limits(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    quote = await b.catalog.quote(s, c.id, new("base:90", extra=2))
    # spec 3.3: (199 + 2 × 50) × 3 × (1 − 10 %) = 807.30 ₽; the discount line is the difference
    assert lines(quote) == [("base", 59_700), ("devices", 30_000), ("period_discount", -8_970)]
    assert quote.total_kop == sum(amount for _, amount in lines(quote)) == 80_730
    for too_many in (98, 99):  # 3 + 98 > 100, the general limit
        with pytest.raises(InvalidInput) as refused:
            await b.catalog.quote(s, c.id, new(extra=too_many))
        assert refused.value.code == "devices_invalid"
    set_product(h, s, "base", extra_device_price=None)
    with pytest.raises(InvalidInput):
        await b.catalog.quote(s, c.id, new(extra=1))
    assert (await b.catalog.quote(s, c.id, new())).device_limit == 3


# (b) Another number of devices on renewal


async def test_a_renewal_with_more_devices_pays_them_for_the_rest_of_the_term(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new())
    sub_id = settled.subscription_id
    place(h, s, sub_id, b.clock.now() - 10 * DAY)
    _, (before,) = _sub(h, s, sub_id)
    quote = await b.catalog.quote(s, c.id, renew(sub_id, 2))
    midterm = rubles_up(Decimal(50) * 2 * Decimal(20 * 86400) / MONTH)  # 66.67 -> 67 ₽
    assert midterm == 6_700
    assert lines(quote) == [("base", 19_900), ("devices", 10_000), ("devices_midterm", midterm)]
    assert quote.total_kop == 36_600 and quote.device_limit == 5 and quote.warnings == ()
    stars = await b.catalog.quote(s, c.id, renew(sub_id, 2, method="stars"))
    assert stars.total_stars == 244  # 366 ₽ at 1.5 ₽ a star
    await pay(h, s, c, renew(sub_id, 2))
    sub, (current, renewal) = _sub(h, s, sub_id)
    assert sub.devices_limit == 5, "the new number applies at once"
    assert current.devices == renewal.devices == 5
    assert current.paid_value == before.paid_value + Decimal("67.00")
    assert renewal.paid_value == Decimal("299.00")
    place(h, s, sub_id, b.clock.now() - 31 * DAY)  # the renewal is the current period now
    boundaries(h, s)
    sub, _ = _sub(h, s, sub_id)
    assert (sub.product_id, sub.devices_limit) == ("base", 5)


async def test_a_renewal_with_more_devices_covers_a_prepaid_renewal_too(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new())
    sub_id = settled.subscription_id
    await pay(h, s, c, renew(sub_id, 0))
    place(h, s, sub_id, b.clock.now() - 10 * DAY)
    quote = await b.catalog.quote(s, c.id, renew(sub_id, 1))
    # 50 days left with the prepaid renewal: 50 ₽ × 50 / 30 = 83.33 -> 84 ₽
    assert ("devices_midterm", 8_400) in lines(quote)
    await pay(h, s, c, renew(sub_id, 1))
    sub, segments = _sub(h, s, sub_id)
    assert [x.devices for x in segments] == [4, 4, 4] and sub.devices_limit == 4
    assert sum(x.paid_value for x in segments) == Decimal("199") * 3 + Decimal("50") + Decimal("84")


async def test_a_renewal_with_fewer_devices_applies_at_once_without_refund(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new(extra=2))
    sub_id = settled.subscription_id
    _, (before,) = _sub(h, s, sub_id)
    kept = await b.catalog.quote(s, c.id, renew(sub_id, 2))
    assert lines(kept) == [("base", 19_900), ("devices", 10_000)] and kept.warnings == ()
    quote = await b.catalog.quote(s, c.id, renew(sub_id, 0))
    assert lines(quote) == [("base", 19_900)] and quote.device_limit == 3
    assert quote.warnings == ("device_limit_decreases", "no_refund_for_fewer_devices")
    await pay(h, s, c, renew(sub_id, 0))
    sub, (current, renewal) = _sub(h, s, sub_id)
    assert sub.devices_limit == current.devices == renewal.devices == 3
    assert current.paid_value == before.paid_value, "no refund for fewer devices"
    view = await b.subscriptions.get(s, c.id, sub_id)
    assert view is not None and view.extra_devices == 0


async def test_a_tariff_that_stopped_selling_devices_renews_with_what_fits(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new(extra=2))
    sub_id = settled.subscription_id
    set_product(h, s, "base", extra_device_price=None)
    with pytest.raises(InvalidInput):
        await b.catalog.quote(s, c.id, renew(sub_id, 2))
    quote, _ = await pay(h, s, c, renew(sub_id, 0))
    assert quote.device_limit == 3 and "device_limit_decreases" in quote.warnings
    sub, _ = _sub(h, s, sub_id)
    assert sub.devices_limit == 3


# (c) A tariff change between tariffs with other included devices, until `expires_at`


async def test_an_upgrade_keeps_the_extra_devices_on_a_tariff_with_more_included(
    standalone_harness,
):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    set_product(h, s, "plus", included_devices=5)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new(extra=2))
    sub_id = settled.subscription_id
    assert [t.id for t in await b.catalog.tariffs(s, c.id, "change", sub_id)] == ["plus"]
    place(h, s, sub_id, b.clock.now() - 10 * DAY)
    quote = await b.catalog.quote(s, c.id, change(sub_id, "plus"))
    # base with 2 extra devices 299 ₽, plus with them 299 + 2 × 50 ₽: 100 ₽ for 20 of 30 days
    expected = kopecks_up(Decimal(100) * 20 / 30)
    assert quote.kind == "upgrade" and lines(quote) == [("upgrade", expected)] == [
        ("upgrade", 6_667)
    ]
    assert (quote.device_limit, quote.extra_devices, quote.warnings) == (7, 2, ())
    stars = await b.catalog.quote(
        s,
        c.id,
        QuoteRequest(purpose="change", tariff_id="plus", subscription_id=sub_id, method="stars"),
    )
    assert stars.total_stars == 45  # 66.67 ₽ at 1.5 ₽ a star, rounded up
    await pay(h, s, c, change(sub_id, "plus"))
    boundaries(h, s)
    sub, (segment,) = _sub(h, s, sub_id)
    assert (sub.product_id, sub.devices_limit) == ("plus", 7)
    assert (segment.product_id, segment.devices) == ("plus", 7)
    view = await b.subscriptions.get(s, c.id, sub_id)
    assert view is not None and view.extra_devices == 2


async def test_an_upgrade_worth_nothing_more_is_applied_without_payment(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    set_product(h, s, "plus", included_devices=4, extra_device_price=None)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new(extra=2))
    sub_id = settled.subscription_id
    quote, done = await pay(h, s, c, change(sub_id, "plus"))
    # plus sells no extra devices: 4 devices for 299 ₽ against base with 5 for 299 ₽
    assert quote.kind == "upgrade" and quote.total_kop == 0 and done.subscription_id == sub_id
    assert quote.device_limit == 4 and quote.warnings == ("device_limit_decreases",)
    sub, (segment,) = _sub(h, s, sub_id)
    assert (sub.product_id, sub.devices_limit, segment.devices) == ("plus", 4, 4)


async def test_a_downgrade_to_fewer_included_devices_stretches_the_term(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    set_product(h, s, "plus", included_devices=5)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new("plus:30"))
    sub_id = settled.subscription_id
    place(h, s, sub_id, b.clock.now() - 10 * DAY)
    quote, _ = await pay(h, s, c, change(sub_id, "base"))
    assert quote.kind == "downgrade" and quote.total_kop == 0
    assert quote.device_limit == 3 and quote.warnings == ("device_limit_decreases",)
    stretched = int(Decimal(20 * 86400) * 299 / 199)  # plus 299 ₽ against base 199 ₽
    sub, (segment,) = _sub(h, s, sub_id)
    assert sub.expires_at == b.clock.now() + timedelta(seconds=stretched) == segment.ends_at
    assert (sub.product_id, sub.devices_limit, segment.devices) == ("base", 3, 3)


async def test_an_upgrade_holds_for_the_prepaid_renewal(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new())
    sub_id = settled.subscription_id
    await pay(h, s, c, renew(sub_id, 0))
    place(h, s, sub_id, b.clock.now() - 10 * DAY)
    _, (_, prepaid) = _sub(h, s, sub_id)
    quote, _ = await pay(h, s, c, change(sub_id, "plus"))
    # 100 ₽ a month more: 20 days of the current period and the whole prepaid one, rounded once
    assert quote.total_kop == kopecks_up(Decimal(100) * 20 / 30 + 100) == 16_667
    sub, segments = _sub(h, s, sub_id)
    assert [(x.product_id, x.devices) for x in segments] == [("plus", 3), ("plus", 3)]
    assert (segments[1].starts_at, segments[1].ends_at) == (prepaid.starts_at, prepaid.ends_at)
    place(h, s, sub_id, b.clock.now() - 35 * DAY)  # the prepaid period is current now
    boundaries(h, s)
    sub, _ = _sub(h, s, sub_id)
    assert (sub.product_id, sub.devices_limit) == ("plus", 3)
    assert await b.catalog.tariffs(s, c.id, "renew", sub_id) == [
        t for t in await b.catalog.tariffs(s, c.id, "new", None) if t.id == "plus"
    ]


async def test_a_downgrade_holds_for_the_prepaid_renewal(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new("plus:30"))
    sub_id = settled.subscription_id
    await pay(h, s, c, renew(sub_id, 0, option="plus:30"))
    place(h, s, sub_id, b.clock.now() - 10 * DAY)
    await pay(h, s, c, change(sub_id, "base"))
    first = int(Decimal(20 * 86400) * 299 / 199)
    second = int(Decimal(30 * 86400) * 299 / 199)
    sub, (current, prepaid) = _sub(h, s, sub_id)
    assert [x.product_id for x in (current, prepaid)] == ["base", "base"]
    assert current.ends_at == b.clock.now() + timedelta(seconds=first) == prepaid.starts_at
    assert prepaid.ends_at == current.ends_at + timedelta(seconds=second) == sub.expires_at
    place(h, s, sub_id, b.clock.now() - 50 * DAY)
    boundaries(h, s)
    sub, _ = _sub(h, s, sub_id)
    assert sub.product_id == "base"


# (d) A second subscription


async def test_a_second_subscription_paid_from_the_balance(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    _, first = await pay(h, s, c, new())
    await h.store_raw_setting(s, "balance.enabled", True)  # orders are paid from the balance
    topup = await b.balance.topup(
        s, c.id, TopupRequest(request_key=key(s), amount_kop=60_000, method="merchant")
    )
    await b.payments.settle(s, topup.id, fact(topup, b.clock.now()))
    quote = await b.catalog.quote(s, c.id, new("plus:30", extra=1, method="balance"))
    assert quote.total_kop == 34_900 and quote.device_limit == 4
    second = await b.balance.pay(s, c.id, quote.id, key(s))
    assert second.subscription_id not in (None, first.subscription_id)
    views = await b.subscriptions.list(s, c.id)
    assert [(v.seq, v.tariff_id, v.device_limit) for v in views] == [(1, "base", 3), (2, "plus", 4)]
    assert (await b.subscriptions.profile(s, c.id)).subscriptions == 2
    third = await b.catalog.quote(s, c.id, new(method="balance"))
    await b.balance.pay(s, c.id, third.id, key(s))
    assert len(await b.subscriptions.list(s, c.id)) == 3 and third.kind == "purchase"
    assert (await b.balance.account(s, c.id)).balance_kop == 60_000 - 34_900 - 19_900
    with h.shop(s).db.transaction() as session:
        assert session.scalar(select(Account.next_subscription_seq)) == 4


async def test_two_second_subscriptions_paid_at_once_get_their_own_numbers(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    await pay(h, s, c, new())
    opened = []
    for request in (new(), new("plus:30")):  # the same order would get the same invoice again
        quote = await b.catalog.quote(s, c.id, request)
        opened.append(await open_payment(b, s, c, quote))
    assert opened[0].id != opened[1].id
    outcomes = await race(
        *((lambda p=p: b.payments.settle(s, p.id, fact(p, b.clock.now()))) for p in opened)
    )
    settled = [o.unwrap() for o in outcomes]
    assert len({x.subscription_id for x in settled}) == 2
    views = await b.subscriptions.list(s, c.id)
    assert [v.seq for v in views] == [1, 2, 3]
    assert {v.tariff_id for v in views[1:]} == {"base", "plus"}


async def test_the_old_one_subscription_flows_still_refuse_a_second(standalone_harness):
    """The running bot's cabinet shows one subscription until stage 3 moves it to the core."""
    h = standalone_harness
    s = await h.new_shop()
    c = await customer(h, s)
    await pay(h, s, c, new())
    engine = Commerce(h.shop(s).db, local_test=True)
    with pytest.raises(Exception) as refused:
        engine.quote(int(c.id), "base", 30, "purchase")
    assert getattr(refused.value, "code", None) == "subscription_exists"


async def test_a_second_subscription_reaches_the_panel_with_its_number(
    standalone_harness, monkeypatch
):
    monkeypatch.setattr(
        payment_services,
        "payment_methods",
        lambda: dict.fromkeys(("platega", "telegram_stars"), True),
    )
    h = standalone_harness
    s, shop, panel, commerce = await _production_shop(h)
    with shop.db.transaction() as session:
        session.add(Setting(key="payment_methods", value=engine_methods("platega")))
    b = h.backends(s)
    c = await customer(h, s)
    _, first = await pay(h, s, c, new())
    _, second = await pay(h, s, c, new(extra=2))
    commerce.provisioning.run_jobs()
    one, jobs = _row(shop, first.subscription_id)
    two, _ = _row(shop, second.subscription_id)
    assert jobs["provision"][0] == "done", jobs
    assert one.rw_username and two.rw_username == one.rw_username + "-2"
    users = {u["username"]: u for u in panel.users.values()}
    assert users[one.rw_username]["hwidDeviceLimit"] == 3
    assert users[two.rw_username]["hwidDeviceLimit"] == 5
    # a renewal with more devices raises the panel's limit at once
    await pay(h, s, c, renew(first.subscription_id, 1))
    commerce.provisioning.run_jobs()
    assert users[one.rw_username]["hwidDeviceLimit"] == 4
    assert [v.seq for v in await b.subscriptions.list(s, c.id)] == [1, 2]


# Money review of the gaps (2.12.2026)


def minimum_payment(h, s, rubles: str) -> None:
    """The installation's minimum external payment (`payment_methods`)."""
    methods = engine_methods("platega") | {"minimum_subscription_amount": rubles}
    with h.shop(s).db.transaction() as session:
        session.add(Setting(key="payment_methods", value=methods))


async def test_bought_devices_cost_the_rest_of_the_term(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new("base:90"))
    sub_id = settled.subscription_id
    await pay(h, s, c, renew(sub_id, None, option="base:90"))
    place(h, s, sub_id, b.clock.now())
    devices = QuoteRequest(purpose="extra_devices", subscription_id=sub_id, extra_devices=2)
    quote = await b.catalog.quote(s, c.id, devices)
    # 50 ₽ × 2 for 180 days left, prepaid renewal included: 600 ₽, not one month's 100 ₽
    assert lines(quote) == [("devices", 60_000)] and quote.device_limit == 5
    await pay(h, s, c, devices)
    sub, segments = _sub(h, s, sub_id)
    assert sub.devices_limit == 5 and [x.devices for x in segments] == [5, 5]
    assert sum(x.paid_value for x in segments) == Decimal("537.30") * 2 + Decimal(600)


async def test_bought_devices_below_the_minimum_payment_are_refused(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new())
    sub_id = settled.subscription_id
    minimum_payment(h, s, "100.00")
    place(h, s, sub_id, b.clock.now() - 29 * DAY)  # 1 day left: 50 ₽ / 30 -> 2 ₽
    devices = QuoteRequest(purpose="extra_devices", subscription_id=sub_id, extra_devices=1)
    with pytest.raises(Conflict) as refused:
        await b.catalog.quote(s, c.id, devices)
    assert refused.value.code == "devices_below_minimum" and "продлении" in refused.value.message


async def test_an_upgrade_below_the_minimum_payment_costs_the_minimum(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new())
    sub_id = settled.subscription_id
    minimum_payment(h, s, "100.00")
    place(h, s, sub_id, b.clock.now() - 30 * DAY + timedelta(hours=1))
    quote = await b.catalog.quote(s, c.id, change(sub_id, "plus"))
    # 100 ₽ a month more for one hour: 0.14 ₽, raised to the minimum payment
    assert lines(quote) == [("upgrade", 14), ("minimum", 9_986)] and quote.total_kop == 10_000


@pytest.mark.parametrize("extra_price", [None, Decimal("50.00")])
async def test_a_bound_renewal_up_to_a_raised_included_number_is_free(
    standalone_harness, monkeypatch, extra_price
):
    monkeypatch.setattr(
        payment_services,
        "payment_methods",
        lambda: dict.fromkeys(("platega", "telegram_stars"), True),
    )
    h = standalone_harness
    s, shop, panel, commerce = await _production_shop(h)
    with shop.db.transaction() as session:
        session.add(Setting(key="payment_methods", value=engine_methods("platega")))
    b = h.backends(s)
    c = await customer(h, s)
    _, first = await pay(h, s, c, new())
    commerce.provisioning.run_jobs()  # the panel holds the limit of 3 now
    set_product(h, s, "base", included_devices=4, extra_device_price=extra_price)
    quote = await b.catalog.quote(s, c.id, renew(first.subscription_id, None))
    assert lines(quote) == [("base", 19_900)] and quote.device_limit == 4
    assert quote.warnings == ()


async def test_gift_time_after_the_paid_term_is_upgraded_for_money(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new())
    sub_id = settled.subscription_id
    place(h, s, sub_id, b.clock.now())
    with h.shop(s).db.transaction() as session:
        paid = session.scalars(select(Segment).where(Segment.subscription_id == sub_id)).one()
        session.add(
            Segment(
                subscription_id=sub_id,
                product_id="base",
                starts_at=paid.ends_at,
                ends_at=paid.ends_at + timedelta(days=365),
                devices=3,
                paid_value=Decimal(0),
                price_basis={},
                kind="owner_gift",
            )
        )
        session.get(SubscriptionRow, sub_id).expires_at = paid.ends_at + timedelta(days=365)
    quote, _ = await pay(h, s, c, change(sub_id, "plus"))
    # 100 ₽ a month more for the 30 paid days and the 365 gift days at today's prices
    assert quote.total_kop == kopecks_up(Decimal(100) + Decimal(100) * 365 / 30) == 131_667
    sub, (_, gift) = _sub(h, s, sub_id)
    assert gift.product_id == "plus" and gift.paid_value == Decimal("1216.67")
    down, _ = await pay(h, s, c, change(sub_id, "base"))
    # what was paid comes back as time: the whole remainder × 299 / 199 (spec 4.4)
    sub, segments = _sub(h, s, sub_id)
    expected = b.clock.now() + timedelta(days=395) * 299 / 199
    assert down.kind == "downgrade" and [x.product_id for x in segments] == ["base", "base"]
    assert abs(sub.expires_at - expected) < timedelta(seconds=5)


async def test_the_old_paths_refuse_what_would_leave_fewer_devices(standalone_harness):
    """The old bot and the cabinet warn about nothing before payment (until row 3.8)."""
    h = standalone_harness
    s = await h.new_shop()
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new(extra=2))
    sub_id = settled.subscription_id
    engine = Commerce(h.shop(s).db, local_test=True)
    set_product(h, s, "plus", included_devices=4, extra_device_price=None)
    with pytest.raises(DomainError) as refused:
        engine.quote(int(c.id), "plus", 30, "upgrade", sub_id)
    assert refused.value.code == "device_limit_decreases"
    set_product(h, s, "base", extra_device_price=None)
    with pytest.raises(DomainError) as refused:
        engine.quote(int(c.id), "base", 30, "renew", sub_id)
    assert refused.value.code == "device_price_unknown"


async def test_a_renewal_without_a_number_keeps_the_extra_devices(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    _, settled = await pay(h, s, c, new(extra=2))
    sub_id = settled.subscription_id
    request = QuoteRequest(purpose="renew", option_id="base:30", subscription_id=sub_id)
    assert request.extra_devices is None
    kept = await b.catalog.quote(s, c.id, request)
    assert (kept.device_limit, kept.extra_devices, kept.warnings) == (5, 2, ())
    fewer = await b.catalog.quote(s, c.id, renew(sub_id, 0))
    assert fewer.device_limit == 3 and "device_limit_decreases" in fewer.warnings


async def test_a_new_subscription_warns_of_no_fewer_devices(standalone_harness):
    """A new separate subscription has no limit to lower: no «Лимит устройств уменьшится»."""
    h = standalone_harness
    s = await h.new_shop()
    c = await customer(h, s)
    for extra in (0, 2):
        quote, _ = await pay(h, s, c, new(extra=extra))
        assert quote.kind == "purchase" and quote.warnings == ()
