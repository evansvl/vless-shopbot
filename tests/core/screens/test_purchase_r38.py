"""Row 3.8: rules of the old bot's checkout tests on the core purchase screens (memory backend).

Each test names the old test it replaces in its docstring (tests/retired_tests.toml, gap 4a).
The old tests patched the service's quote; here a catalog wrapper changes the port's quote the
same way (`QuoteSpy`), so the screen shows what the port said and nothing it computed itself.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from vless_shopbot_core.bot import purchase
from vless_shopbot_core.look import rub
from vless_shopbot_core.models import LegalDocument, LegalSet, QuoteLine, TariffOption
from vless_shopbot_core.money.bonuses import split_bonus
from vless_shopbot_core.money.referrals import JournalEntry
from vless_shopbot_core.testing.data import MERCHANT_MIN_KOP
from vless_shopbot_core.texts import TEXTS, render

from .fixture import LIMITED_SID, NOW, PROMO_CODE, TARIFFS, Fixture
from .runner import World, callback_update, open_world
from .test_info_promo import memory_backend, ports, press, screen, send
from .test_purchase import bought, checkout_data, merchant, no_error, tap

STALE = TEXTS["stale_title"].default
UNAVAILABLE = TEXTS["product_unavailable_title"].default
NO_METHODS = TEXTS["payment_methods_none"].default
PENDING_PRICE = TEXTS["period_price_pending"].default


# Helpers


class QuoteSpy:
    """The catalog port with every quote request recorded and, with `adjust`, the port's quote
    changed as the old tests changed the service's quote."""

    def __init__(self, adjust=None):
        self.inner = None
        self.adjust = adjust
        self.requests = []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def quote(self, s, customer_id, request):
        self.requests.append(request)
        quote = await self.inner.quote(s, customer_id, request)
        return self.adjust(quote) if self.adjust is not None else quote


class SpyHarness:
    def __init__(self, inner, spy: QuoteSpy):
        self.inner = inner
        self.spy = spy

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def backends(self, s):
        built = self.inner.backends(s)
        self.spy.inner = built.catalog
        return replace(built, catalog=self.spy)


def spied(backend, adjust=None) -> QuoteSpy:
    spy = QuoteSpy(adjust)
    backend.harness = SpyHarness(backend.harness, spy)
    return spy


async def setting(world: World, path: str, value) -> None:
    await world.harness.store_raw_setting(world.scope, path, value)


async def give_bonus(world: World, amount_kop: int) -> None:
    platform = world.backend.platform
    bonus = JournalEntry(
        journal="bonus",
        kind="referral",
        customer_id=world.seeded.customer_id,
        amount_kop=amount_kop,
        level=1,
        payment_id="example-payment",
    )
    platform._write_journal(platform.state(world.scope), [bonus])


async def to_methods(world: World, tariff: str = "Стандартный", period: str = "1 месяц") -> None:
    await send(world, "/start")
    for label in ("Каталог", tariff, period, "Продолжить"):
        await press(world, label)


def buttons(world: World) -> list[str]:
    return screen(world)[1]


# Quote: dates in the shop's zone (test_checkout_moscow)


async def test_quote_dates_are_moscow_time_across_the_day_rollover():
    """test_quote_dates_are_readable_moscow_including_day_rollover: 23:15 UTC is the next day
    02:15 МСК; the end and the validity of the quote are never shown as ISO."""
    ends = datetime(2026, 12, 6, 23, 15, 45, 283623, tzinfo=UTC)
    valid = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    backend = memory_backend()
    spied(backend, lambda q: replace(q, resulting_expires_at=ends, expires_at=valid))
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await to_methods(world)
        await press(world, await merchant(world))
        text = no_error(world)
        assert "Срок после операции: </b>07.12.2026 02:15 МСК" in text, text
        assert "Расчёт действует до: </b>01.12.2026 13:00 МСК" in text, text
        assert "2026-12-06" not in text and "T23:15" not in text
    finally:
        await world.close()


# Back over a skipped step (test_checkout_moscow)


async def test_back_after_bonuses_appear_returns_to_the_bonus_step(memory_screens):
    """test_return_from_skipped_sources_rechecks_balance_and_restores_source_navigation: the
    bonus step skipped without bonuses is asked again once they appear, and «Назад» from the
    methods then leads to it."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await to_methods(world)
        assert "Способ оплаты" in no_error(world)
        await press(world, "Назад")
        assert "Сколько устройств?" in no_error(world)
        await give_bonus(world, 2_000)
        await press(world, "Продолжить")
        text, labels = screen(world)
        assert "Источники оплаты" in text and "💵 Без бонусов" in labels, text
        await press(world, "Без бонусов")
        assert "Способ оплаты" in no_error(world)
        await press(world, "Назад")
        text, labels = screen(world)
        assert "Источники оплаты" in text and "💵 Без бонусов" in labels, text
    finally:
        await world.close()


# Owner text of a tariff (test_dispatcher)


async def test_the_periods_screen_escapes_the_tariff_title_and_description():
    """test_editable_product_semantic_emoji_and_text_use_same_nodes: the owner's title and
    description are text, not HTML; the description comes after the tariff is picked. Custom
    emoji in a tariff title is owner question Q4 and not checked here."""
    standard, universal = TARIFFS
    owner = replace(standard, title="Новый <тариф>", description="Описание &")
    world = await open_world(
        memory_backend(tariffs=(owner, universal)), Fixture(subscriptions=False)
    )
    try:
        await send(world, "/start")
        await press(world, "Каталог")
        text, labels = screen(world)
        assert "📦 Новый <тариф>" in labels
        assert "Описание" not in text
        await press(world, "Новый <тариф>")
        text = no_error(world)
        assert "Новый &lt;тариф&gt;" in text and "Описание &amp;" in text, text
        assert "<тариф>" not in text and "Описание &\n" not in text
    finally:
        await world.close()


# The owner's catalog heading (test_owner_catalog_rendering)


async def test_the_owner_catalog_heading_replaces_the_title_and_adds_no_tariff_text(memory_screens):
    """test_owner_catalog_introduction_has_no_generated_product_text: the owner's
    `catalog_title` is the whole text of the catalog; tariffs are only buttons."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await setting(world, "texts.overrides", {"catalog_title": "Авторский каталог"})
        await send(world, "/start")
        await press(world, "Каталог")
        text, labels = screen(world)
        assert text == "<b>🛒 Авторский каталог</b>", text
        assert labels == ["📦 Стандартный", "📦 Универсальный", "⬅️ Назад", "🏠 Главное меню"]
    finally:
        await world.close()


# Lines of the quote as the port itemises them (test_owner_catalog_rendering,
# test_owner_flow_regressions)


def itemised(quote):
    """The port's quote of 99 ₽ with a period discount, another discount, a promo code and a
    discount for the payment method, as the standalone catalog itemises an engine quote."""
    lines = (
        QuoteLine(kind="base", amount_kop=9_900),
        QuoteLine(kind="period_discount", amount_kop=-1_000),
        QuoteLine(kind="discount", amount_kop=-200, detail="renewal_campaign"),
        QuoteLine(kind="promo", amount_kop=-1_000, detail="OWNER"),
        QuoteLine(kind="discount", amount_kop=-300, detail="payment_method"),
    )
    return replace(quote, lines=lines, total_kop=7_400)


async def test_the_quote_names_promo_period_other_and_method_discounts():
    """test_quote_itemizes_actual_promo_other_and_payment_discounts: each discount on its own
    line with its name and the port's amount; the method discount in the method line."""
    backend = memory_backend()
    spied(backend, itemised)
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await to_methods(world)
        await press(world, await merchant(world))
        text = no_error(world)
        assert "Промокод OWNER: </b>-10,00 ₽" in text, text
        assert "Скидка за период: </b>-10,00 ₽" in text, text
        assert "Кампания продления: </b>-2,00 ₽" in text, text
        assert "Скидка за способ оплаты: -3,00 ₽" in text, text
        assert "Итого: </b>74,00 ₽" in text, text
        # The method discount is not a line of its own.
        assert text.count("-3,00 ₽") == 1, text
    finally:
        await world.close()


@pytest.mark.parametrize(
    "source,expected",
    [
        ("near_expiry_renewal", "Скидка на продление"),
        ("renewal_campaign", "Кампания продления"),
        ("loyalty", "Скидка за стаж"),
        ("configured_secondary", "Скидка по условиям тарифа"),
        ("", "Другие скидки"),
        ("unknown_source", "Другие скидки"),
    ],
)
async def test_the_second_discount_is_named_by_its_source(source, expected):
    """test_quote_identifies_the_selected_discount_without_promising_other_candidate (plan
    10.16, Б4): the line names the discount the port chose, as the old bot named it; a source
    the core does not know keeps «Другие скидки». The old bot added the percent, the core
    shows the port's amount."""

    def secondary(quote):
        lines = (
            QuoteLine(kind="base", amount_kop=9_900),
            QuoteLine(kind="discount", amount_kop=-990, detail=source),
        )
        return replace(quote, lines=lines, total_kop=8_910)

    backend = memory_backend()
    spied(backend, secondary)
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await to_methods(world)
        await press(world, await merchant(world))
        text = no_error(world)
        assert f"{expected}: </b>-9,90 ₽" in text, text
        others = {"Скидка на продление", "Кампания продления", "Другие скидки"} - {expected}
        assert not any(other in text for other in others), text
    finally:
        await world.close()


async def test_bonuses_and_a_named_coupon_are_separate_lines():
    """test_quote_labels_wallet_spend_separately_from_named_coupon[fixed_rub-5-]: «Бонусы со
    счёта» and «Промокод COUPON» are two lines with their own amounts."""

    def coupon(quote):
        lines = (
            QuoteLine(kind="base", amount_kop=9_900),
            QuoteLine(kind="promo", amount_kop=-2_200, detail="COUPON"),
            QuoteLine(kind="bonus", amount_kop=-500),
        )
        return replace(quote, lines=lines, total_kop=7_200, bonus_kop=500)

    backend = memory_backend()
    spied(backend, coupon)
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await to_methods(world)
        await press(world, await merchant(world))
        text = no_error(world)
        assert "Промокод COUPON: </b>-22,00 ₽" in text, text
        assert "Бонусы со счёта: </b>-5,00 ₽" in text, text
        assert "Итого: </b>72,00 ₽" in text, text
    finally:
        await world.close()


# Payment methods (test_payment_method_choice, test_internal_cash_method)


async def test_changing_the_method_requotes_the_same_order():
    """test_bot_method_change_requotes_same_product_period_and_bonus_source: «Изменить способ
    оплаты» keeps the tariff, period, devices and the bonus choice; only the method changes."""
    backend = memory_backend()
    spy = spied(backend)
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await setting(world, "payments.methods", {"card": True, "sbp": True})
        await give_bonus(world, 2_000)
        await send(world, "/start")
        for label in ("Каталог", "Универсальный", "3 месяца", "Больше", "Продолжить"):
            await press(world, label)
        await press(world, "Использовать допустимые бонусы")
        methods = await ports(world).merchant.methods(world.scope)
        first, second = methods[0], methods[1]
        await press(world, first.title)
        no_error(world)
        before = spy.requests[-1]
        await press(world, "Изменить способ оплаты")
        assert "Способ оплаты" in no_error(world)
        await press(world, second.title)
        text = no_error(world)
        after = spy.requests[-1]
        assert before.merchant_method == first.id and after.merchant_method == second.id
        assert after == replace(before, merchant_method=second.id)
        assert after.tariff_id == "universal" and after.extra_devices == 1 and after.use_bonus
        assert f"Способ оплаты: {second.title}" in text, text
    finally:
        await world.close()


async def test_a_method_discount_gives_the_ports_total():
    """test_bot_requires_method_before_quote_and_uses_authoritative_discounted_total: no quote
    is asked before a method; the quote of a discounted method shows the port's total."""

    def discounted(quote):
        if quote.request.merchant_method != "sbp":
            return quote
        lines = (
            QuoteLine(kind="base", amount_kop=20_000),
            QuoteLine(kind="discount", amount_kop=-1_683, detail="payment_method"),
        )
        return replace(quote, lines=lines, total_kop=18_317)

    backend = memory_backend()
    spy = spied(backend, discounted)
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await setting(world, "payments.stars_enabled", False)
        await setting(world, "payments.methods", {"card": True, "sbp": True})
        await to_methods(world)
        assert "Способ оплаты" in no_error(world)
        assert spy.requests == [], spy.requests
        sbp = next(m for m in await ports(world).merchant.methods(world.scope) if m.id == "sbp")
        await press(world, sbp.title)
        text = no_error(world)
        assert [r.merchant_method for r in spy.requests] == ["sbp"]
        assert "Итого: </b>183,17 ₽" in text and "Стоимость: </b>200,00 ₽" in text, text
        assert f"Способ оплаты: {sbp.title}\nСкидка за способ оплаты: -16,83 ₽" in text, text
    finally:
        await world.close()


def _rubles_only():
    """The fixture tariffs without a price in stars: with no merchant method nothing pays."""
    return tuple(
        replace(t, options=tuple(replace(o, price_stars=None) for o in t.options)) for t in TARIFFS
    )


async def test_without_methods_no_quote_is_asked():
    """test_method_becoming_unavailable_and_empty_catalog_never_request_quote (empty catalog):
    no method fits the order: «Способы оплаты временно недоступны», no button to pay and no
    quote. With no method at all the shop does not sell: the catalog is empty."""
    backend = memory_backend(tariffs=_rubles_only())
    spy = spied(backend)
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await setting(world, "payments.methods", {"card": False})
        await to_methods(world)
        text, labels = screen(world)
        assert NO_METHODS in text, text
        assert labels == ["⬅️ Назад", "🏠 Главное меню"], labels
        assert spy.requests == []
        await setting(world, "payments.stars_enabled", False)
        await send(world, "/start")
        await press(world, "Каталог")
        text, labels = screen(world)
        assert render("catalog_empty") in text and "📦 Стандартный" not in labels, text
        assert spy.requests == []
    finally:
        await world.close()


async def test_a_stale_method_button_asks_no_quote_and_shows_the_methods():
    """test_method_becoming_unavailable_and_empty_catalog_never_request_quote (stale method):
    a method the merchant dropped after the step of methods is not quoted; the step of methods
    is shown again, without it."""
    backend = memory_backend()
    spy = spied(backend)
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await setting(world, "payments.methods", {"card": True, "sbp": True})
        await to_methods(world)
        sbp = next(m for m in await ports(world).merchant.methods(world.scope) if m.id == "sbp")
        data, message_id = world.session.find(sbp.title)
        await setting(world, "payments.methods", {"card": True, "sbp": False})
        await world.app.feed(world.bot, callback_update(world, data, message_id))
        text, labels = screen(world)
        no_error(world)
        assert "Способ оплаты" in text and "Проверьте заказ" not in text, text
        assert sbp.title not in labels and await merchant(world) in labels, labels
        assert not any(r.merchant_method == "sbp" for r in spy.requests), spy.requests
        # «Назад» from here goes to the devices, not to the methods again.
        await press(world, "Назад")
        assert "Сколько устройств?" in no_error(world)
    finally:
        await world.close()


async def _cash_only(fund_kop: int) -> tuple[str, list[str], int]:
    """No merchant method and a tariff without a price in stars, the balance off with
    `fund_kop` left on it: the screen after «Продолжить» and the port's total of the order."""
    world = await open_world(memory_backend(tariffs=_rubles_only()), Fixture(subscriptions=False))
    try:
        await setting(world, "payments.methods", {"card": False})
        if fund_kop:
            customer = world.seeded.customer_id
            await world.harness.adjust_balance(world.scope, customer, fund_kop, "Тест", "adj_1")
        await to_methods(world)
        text, labels = screen(world)
        no_error(world)
        return text, labels, TARIFFS[0].options[0].price_kop or 0
    finally:
        await world.close()


PRICE_KOP = TARIFFS[0].options[0].price_kop or 0


@pytest.mark.money
@given(
    fund_kop=st.one_of(
        st.integers(min_value=-300, max_value=300).map(lambda d: max(0, PRICE_KOP + d)),
        st.integers(min_value=0, max_value=30_000),
    )
)
@example(fund_kop=PRICE_KOP - 1)
@example(fund_kop=PRICE_KOP)
@example(fund_kop=0)
def test_without_methods_money_left_pays_only_an_order_it_covers(fund_kop):
    """test_empty_gateway_catalog_explicit_cash_uses_only_authoritative_internal_quote: with no
    method to pay by, money left on the account pays the port's total when it covers it («С
    баланса»); short of it there is no button to pay and no order."""
    text, labels, total = asyncio.run(_cash_only(fund_kop))
    pay = "👛 С баланса"
    if fund_kop >= total:
        assert pay in labels, labels
        assert f"Итого: </b>{rub(total)}" in text, text
        assert f"{rub(fund_kop)}" in text, text
    else:
        assert pay not in labels and not any("Создать заказ" in b for b in labels), labels
        assert NO_METHODS in text, text


# Periods and their prices (test_period_upfront_price)


def _texts(key, **params):
    return render(key, params)


CTX = SimpleNamespace(texts=_texts)


@pytest.mark.money
@given(
    months=st.integers(min_value=1, max_value=36),
    discount=st.integers(min_value=0, max_value=99),
    price=st.integers(min_value=0, max_value=10**10),
)
def test_a_period_button_shows_the_options_own_price(months, discount, price):
    """test_buttons_show_exact_server_period_price_currency_and_unchanged_callbacks[RUB]: the
    price on a period button is the port's `price_kop` exactly, whatever monthly × months ×
    discount would give."""
    option = TariffOption(
        id="t-30", days=30 * months, months=months, discount_percent=discount, price_kop=price
    )
    text = purchase._period_label(CTX, option)
    assert text.endswith(f" · {rub(price)}"), text
    assert f"({30 * months} дней)" in text or f"({30 * months} день)" in text, text


async def test_period_buttons_carry_no_price_and_ask_no_quote():
    """test_buttons_show_exact_server_period_price_currency_and_unchanged_callbacks[RUB]: the
    port's period price (not 99 × 3 × 0.9) on the button, the button data has no price, the
    screen explains that discounts and bonuses come in the quote, and no quote is asked."""
    standard, universal = TARIFFS
    odd = replace(standard.options[1], price_kop=73_127)
    tariff = replace(standard, options=(standard.options[0], odd, *standard.options[2:]))
    backend = memory_backend(tariffs=(tariff, universal))
    spy = spied(backend)
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await send(world, "/start")
        await press(world, "Каталог")
        await press(world, "Стандартный")
        text, labels = screen(world)
        assert "📆 3 месяца (90 дней) · скидка 10% · 731,27 ₽" in labels, labels
        assert "267,30 ₽" not in "".join(labels)
        assert render("periods_notice") in text
        periods = [e["d"] for e in (await world.menu()).values() if e["a"] == "device_count"]
        assert len(periods) == 4
        assert all(not {"price", "price_kop", "currency"} & data.keys() for data in periods)
        assert spy.requests == []
    finally:
        await world.close()


@pytest.mark.parametrize("gone", ["missing", "replaced"])
async def test_an_old_tariff_button_opens_no_periods_for_a_tariff_no_longer_sold(gone):
    """test_old_product_button_never_opens_periods_for_unavailable_lot[missing]: the tariff left
    the catalog after the catalog screen; its button says «Тариф недоступен», offers the
    catalog and no period. Disabled and hidden tariffs are the standalone store's
    (tests/standalone/screens/test_purchase_standalone_r38.py)."""
    standard, universal = TARIFFS
    backend = memory_backend()
    spy = spied(backend)
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await send(world, "/start")
        await press(world, "Каталог")
        data, message_id = world.session.find("Стандартный")
        state = backend.platform.state(world.scope)
        state.tariffs = [universal] if gone == "missing" else [replace(standard, id="other")]
        await world.app.feed(world.bot, callback_update(world, data, message_id))
        text, labels = screen(world)
        assert UNAVAILABLE in text, text
        assert labels == ["⬅️ Назад", "🏠 Главное меню"], labels
        assert not any(e["a"] == "device_count" for e in (await world.menu()).values())
        await press(world, "Назад")
        assert "Выберите тариф" in screen(world)[0]
        assert spy.requests == []
    finally:
        await world.close()


async def test_back_from_the_methods_keeps_the_period_prices_and_pays_nothing():
    """test_real_callbacks_keep_prices_on_back_and_never_start_payment: «Назад» walks back to
    the periods with their prices, then the catalog and the menu; nothing is quoted or paid."""
    backend = memory_backend()
    spy = spied(backend)
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        # Without stars the step of methods asks no quote (stars ask one for the invoice limit).
        await setting(world, "payments.stars_enabled", False)
        await to_methods(world, period="3 месяца")
        assert "Способ оплаты" in no_error(world)
        await press(world, "Назад")
        await press(world, "Назад")
        text, labels = screen(world)
        assert "Выберите период" in text, text
        assert "📆 3 месяца (90 дней) · скидка 10% · 267,30 ₽" in labels, labels
        await press(world, "Назад")
        assert "Выберите тариф" in screen(world)[0]
        await press(world, "Главное меню")
        assert "Меню Example VPN" in screen(world)[0]
        assert spy.requests == []
        assert await world.backend.latest_payment_id(world.scope) is None
    finally:
        await world.close()


@pytest.mark.money
@given(price=st.one_of(st.none(), st.integers(max_value=-1)))
def test_a_period_without_a_valid_price_is_never_given_one(price):
    """test_unknown_or_invalid_price_is_never_inferred_from_monthly_product[None], [-1]: no
    price or a negative one shows «цена уточняется в расчёте», never a price of its own."""
    option = TariffOption(id="t-90", days=90, months=3, discount_percent=10, price_kop=price)
    text = purchase._period_label(CTX, option)
    assert text == f"3 месяца (90 дней) · скидка 10% · {PENDING_PRICE}", text


@pytest.mark.parametrize("price", [True, float("nan"), "bad", "99.00"])
def test_a_period_price_that_is_not_kopecks_is_refused_by_the_model(price):
    """test_unknown_or_invalid_price_is_never_inferred_from_monthly_product[True], [NaN], [bad]:
    a port cannot hand the screens such a price; the model refuses it."""
    with pytest.raises(TypeError):
        TariffOption(id="t-30", days=30, months=1, price_kop=price)


async def test_a_period_without_a_price_on_the_screen():
    """test_unknown_or_invalid_price_is_never_inferred_from_monthly_product[None] on the
    screen: the other periods keep their prices, nothing is asked of the port."""
    standard, universal = TARIFFS
    unknown = replace(standard.options[0], price_kop=None, price_stars=None)
    tariff = replace(standard, options=(unknown, *standard.options[1:]))
    backend = memory_backend(tariffs=(tariff, universal))
    spy = spied(backend)
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await send(world, "/start")
        await press(world, "Каталог")
        await press(world, "Стандартный")
        labels = buttons(world)
        assert f"📆 1 месяц (30 дней) · {PENDING_PRICE}" in labels, labels
        assert "99,00" not in labels[0]
        assert spy.requests == []
    finally:
        await world.close()


# The quote shows the port's amounts (test_service_v9)


async def _renewal_quote(lines: tuple[QuoteLine, ...], total: int) -> str:
    def given_amounts(quote):
        return replace(quote, lines=lines, total_kop=total)

    backend = memory_backend()
    spied(backend, given_amounts)
    world = await open_world(backend, Fixture())
    try:
        await send(world, "/start")
        await tap(world, f"a:renew:{LIMITED_SID}")
        await press(world, "3 месяца")
        await press(world, "Больше")
        await press(world, "Продолжить")
        await press(world, await merchant(world))
        return no_error(world)
    finally:
        await world.close()


@pytest.mark.money
@given(
    base=st.integers(min_value=0, max_value=10**8),
    devices=st.integers(min_value=1, max_value=10**7),
    method=st.integers(min_value=0, max_value=10**6),
    total=st.integers(min_value=1, max_value=10**8),
)
def test_a_renewal_quote_shows_the_ports_amounts_without_recalculating(
    base, devices, method, total
):
    """test_renewal_quote_renders_authoritative_device_months_and_amount_without_recalculating:
    the devices line, the method discount and «Итого» are the port's, even when they do not add
    up. The old months and unit price lines have no core counterpart (owner decision, row 3.8
    report)."""
    lines = (
        QuoteLine(kind="base", amount_kop=base),
        QuoteLine(kind="devices", amount_kop=devices),
        QuoteLine(kind="discount", amount_kop=-method, detail="payment_method"),
    )
    text = asyncio.run(_renewal_quote(lines, total))
    assert f"Стоимость: </b>{rub(base)}" in text, text
    assert f"Доп. устройства: </b>{rub(devices)}" in text, text
    assert f"Скидка за способ оплаты: {rub(-method)}" in text, text
    assert f"Итого: </b>{rub(total)}" in text, text


# Bonuses above the cap (test_shared_backend)


@pytest.mark.money
@given(
    bonus=st.integers(min_value=1, max_value=50_000),
    cap=st.integers(min_value=1, max_value=100),
)
def test_bonuses_above_the_cap_show_the_capped_ports_quote(bonus, cap):
    """test_bot_bonus_redemption_is_calculated_by_shared_service: «Бонусы со счёта» and «Итого»
    are the port's capped split of the order, never the whole bonus balance."""
    text, quote = asyncio.run(_bonus_quote(bonus, cap))
    price = TARIFFS[1].options[0].price_kop or 0
    split = split_bonus(
        price,
        bonus,
        cap,
        use_bonus=True,
        method="merchant",
        kind="purchase",
        min_payment_kop=MERCHANT_MIN_KOP,
    )
    assert (quote.bonus_kop, quote.total_kop) == (split.bonus_kop, split.payable_kop)
    assert quote.bonus_kop + quote.total_kop == price
    if split.bonus_kop:
        assert f"Бонусы со счёта: </b>{rub(-split.bonus_kop)}" in text, text
    else:
        assert "Бонусы со счёта" not in text, text
    assert f"Итого: </b>{rub(split.payable_kop)}" in text, text


async def _bonus_quote(bonus: int, cap: int):
    backend = memory_backend()
    spy = spied(backend)
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await setting(world, "referrals.bonus_cap", cap)
        await give_bonus(world, bonus)
        await to_methods(world, "Универсальный")
        await press(world, "Использовать допустимые бонусы")
        await press(world, await merchant(world))
        quote = await spy.inner.quote(world.scope, world.seeded.customer_id, spy.requests[-1])
        return no_error(world), quote
    finally:
        await world.close()


# Refused orders (test_shared_backend, test_v6)


async def test_a_stale_quote_is_refused_at_create_order(memory_screens):
    """test_backend_stale_quote_rejected_and_bot_shows_error: «Создать заказ» of a quote the
    port no longer takes (here: expired) shows the refusal and creates no payment."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        sid = await bought(world)
        paid = await world.backend.latest_payment_id(world.scope)
        await send(world, "/start")
        await tap(world, f"a:renew:{sid}")
        await press(world, "1 месяц")
        await press(world, "Продолжить")
        await press(world, await merchant(world))
        no_error(world)
        # The port no longer takes the quote (on standalone a subscription change does this,
        # tests/standalone/screens/test_purchase_standalone_r38.py); the menu button itself is still current.
        state = world.backend.platform.state(world.scope)
        quote_id = (await checkout_data(world))["q"]
        owner, quote = state.quotes[quote_id]
        state.quotes[quote_id] = (owner, replace(quote, expires_at=NOW - timedelta(seconds=1)))
        await press(world, "Создать заказ")
        text, labels = screen(world)
        assert STALE in text, text
        assert not any("Оплатить" in label for label in labels), labels
        assert await world.backend.latest_payment_id(world.scope) == paid
    finally:
        await world.close()


async def test_a_stale_promo_input_activates_nothing_and_quotes_nothing():
    """test_stale_promo_input_does_not_activate_or_create_quote: a code sent after the bot
    stopped waiting for it (`MENU_TTL`) is not activated and no quote is made."""
    backend = memory_backend()
    spy = spied(backend)
    world = await open_world(backend, Fixture())
    try:
        await send(world, "/promo")
        assert render("promo_guide") in screen(world)[0]
        await world.harness.advance(timedelta(seconds=901))
        await send(world, PROMO_CODE)
        text, labels = screen(world)
        assert render("promo_guide") not in text and "Промокод активирован" not in text, text
        assert await ports(world).promos.active(world.scope, world.seeded.customer_id) is None
        assert spy.requests == []
        # The same code while the bot waits is activated: the stale input is what refused it.
        await send(world, "/promo")
        await send(world, PROMO_CODE)
        active = await ports(world).promos.active(world.scope, world.seeded.customer_id)
        assert active is not None and active.code == PROMO_CODE
    finally:
        await world.close()


def _new_terms(state) -> None:
    def document(kind: str) -> LegalDocument:
        return LegalDocument(
            id=f"{kind}-v2",
            kind=kind,  # type: ignore[arg-type]
            version=2,
            template_version=None,
            conditions_hash=f"{kind}-changed",
            url=f"https://example.test/{kind}-v2",
            effective_at=NOW,
        )

    state.legal = LegalSet(terms=document("terms"), policy=document("policy"))


async def test_new_documents_stop_an_old_create_order_but_not_the_access(memory_screens):
    """test_legal_gate_blocks_old_shopping_but_preserves_paid_access_and_cancel: after new
    documents an old «Создать заказ» opens no payment, while «Подключить» of a paid
    subscription still works. The old «cancel» has no core counterpart."""
    world = await open_world(memory_screens, Fixture())
    try:
        await to_methods(world)
        await press(world, await merchant(world))
        no_error(world)
        _new_terms(memory_screens.platform.state(world.scope))
        await press(world, "Создать заказ")
        text, labels = screen(world)
        assert "Заказ:" not in text and not any("Оплатить" in b for b in labels), text
        assert await world.backend.latest_payment_id(world.scope) is None
        await tap(world, "a:subscriptions")
        await press(world, "Стандартный")
        await press(world, "Подключить подписку")
        text = no_error(world)
        assert "vpn.example.test/sub/synthetic-limited" in text, text
    finally:
        await world.close()
