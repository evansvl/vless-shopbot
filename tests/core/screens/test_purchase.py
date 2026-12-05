"""Row 3.4 on the core app: catalog, periods, devices, renewal, tariff change and extra devices.

The `*_flow` functions take any `ScreenBackend`; tests/standalone/screens runs the same flows on
Postgres (plan 7.1: tariff change and extra devices on both sets). Each flow walks the screens to
the quote and then pays it through the ports, so the order the screens built is the one the
backend accepts: extra devices in a new purchase, another number on renewal, a change of tariff
and a second subscription (plan 10.13 item 4, 10.14 item 1). The rest checks on memory what only
the memory backend can switch: tariffs without extra devices, stars, bonuses, refusals.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st

from vless_shopbot_core.bot import purchase
from vless_shopbot_core.errors import Conflict, NotFound
from vless_shopbot_core.models import DeviceTerms, PaymentRequest, QuoteRequest, Settlement
from vless_shopbot_core.money.referrals import JournalEntry
from vless_shopbot_core.testing.contracts._support import fact, key
from vless_shopbot_core.texts import TEXTS, render, validate_override

from .fixture import LIMITED_SID, TARIFFS, Fixture, MemoryScreens
from .runner import World, callback_update, open_world
from .test_info_promo import memory_backend, ports, press, screen, send

ERROR_TITLE = TEXTS["error_title"].default
WARN_FEWER = "Лимит устройств уменьшится до"
WARN_NO_REFUND = "Деньги за остаток срока не возвращаются"


# Helpers


async def tap(world: World, data: str) -> None:
    """A stable button `a:<action>:<id>` pressed on the last message (a reminder, the card)."""
    await world.app.feed(world.bot, callback_update(world, data, world.session.last_message_id()))


async def checkout_data(world: World) -> dict:
    """Data of the «Создать заказ» button on the quote screen (row 3.5 takes it from here)."""
    found = [entry["d"] for entry in (await world.menu()).values() if entry["a"] == "checkout"]
    assert found, "no «Создать заказ» button"
    return found[-1]


async def pay_checkout(world: World) -> Settlement:
    """Pays the order of the quote screen through the ports, as row 3.5 will."""
    data = await checkout_data(world)
    b, s = ports(world), world.scope
    payment = await b.payments.open(
        s,
        world.seeded.customer_id,
        PaymentRequest(
            request_key=key(s),
            quote_id=data["q"],
            method=data["m"],
            merchant_method=data.get("mm"),
        ),
    )
    return await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))


async def bought(world: World, tariff: str = "standard", extra: int = 0) -> str:
    """A subscription bought through the ports; its id."""
    b, s, cid = ports(world), world.scope, world.seeded.customer_id
    option = next(t for t in await b.catalog.tariffs(s, cid, "new", None) if t.id == tariff)
    methods = await b.merchant.methods(s)
    request = QuoteRequest(
        purpose="new",
        option_id=option.options[0].id,
        tariff_id=tariff,
        extra_devices=extra,
        method="merchant",
        merchant_method=methods[0].id,
    )
    quote = await b.catalog.quote(s, cid, request)
    payment = await b.payments.open(
        s,
        cid,
        PaymentRequest(
            request_key=key(s), quote_id=quote.id, method="merchant", merchant_method=methods[0].id
        ),
    )
    settled = await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    assert settled.subscription_id is not None
    return settled.subscription_id


async def merchant(world: World) -> str:
    """The title of the shop's first merchant method, as its button reads."""
    return (await ports(world).merchant.methods(world.scope))[0].title


async def subscription(world: World, sid: str):
    found = await ports(world).subscriptions.get(world.scope, world.seeded.customer_id, sid)
    assert found is not None
    return found


def when(value: datetime) -> str:
    """A moment as the screens show it (the shop's zone is Moscow)."""
    return f"{value.astimezone(ZoneInfo('Europe/Moscow')):%d.%m.%Y %H:%M} МСК"


def no_error(world: World) -> str:
    text = screen(world)[0]
    assert ERROR_TITLE not in text, text
    return text


# Flows for every backend


async def purchase_with_extra_devices_flow(backend) -> None:
    """A second subscription with two extra devices (spec 3.3 «Сколько устройств?»)."""
    world = await open_world(backend, Fixture())
    try:
        customer = world.seeded.customer_id
        before = len(await ports(world).subscriptions.list(world.scope, customer))
        await send(world, "/start")
        await press(world, "Каталог")
        text, labels = screen(world)
        assert "🛒 Выберите тариф" in text and "📦 Стандартный" in labels
        await press(world, "Стандартный")
        text = no_error(world)
        assert "4 устройства включено, +50 ₽/мес за каждое следующее" in text
        await press(world, "1 месяц")
        text, labels = screen(world)
        assert "Сколько устройств?" in text and "Выбрано устройств: 4." in text
        assert "➕ Больше" in labels and "➖ Меньше" not in labels
        await press(world, "Больше")
        await press(world, "Больше")
        text, labels = screen(world)
        assert "Выбрано устройств: 6." in text and "➖ Меньше" in labels
        await press(world, "Продолжить")
        text, labels = screen(world)
        assert "Способ оплаты" in text and await merchant(world) in labels
        await press(world, await merchant(world))
        text, labels = screen(world)
        assert "🧾 Проверьте заказ" in text, text
        assert render("quote_new_subscription") in text
        assert "Стоимость: </b>99,00 ₽" in text and "Доп. устройства: </b>100,00 ₽" in text
        assert "Итого: </b>199,00 ₽" in text and "Устройств: </b>6" in text
        assert f"Способ оплаты: {await merchant(world)}" in text
        assert render("checkout_legal") in text
        assert "✔️ Создать заказ" in labels and "📄 Пользовательское соглашение" in labels
        settled = await pay_checkout(world)
        sub = await subscription(world, settled.subscription_id or "")
        assert (sub.device_limit, sub.extra_devices) == (6, 2)
        subs = await ports(world).subscriptions.list(world.scope, customer)
        assert len(subs) == before + 1 and sub.seq == before + 1
    finally:
        await world.close()


async def renewal_with_fewer_devices_flow(backend) -> None:
    """Renewal keeps the number by default; fewer devices warn before payment (spec 3.3)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        sid = await bought(world, extra=2)
        await send(world, "/start")
        await tap(world, f"a:renew:{sid}")
        text = no_error(world)
        assert "Выберите период" in text and "Стандартный" in text
        await press(world, "1 месяц")
        assert "Выбрано устройств: 6." in screen(world)[0]
        await press(world, "Меньше")
        await press(world, "Меньше")
        assert "Выбрано устройств: 4." in screen(world)[0]
        await press(world, "Продолжить")
        await press(world, await merchant(world))
        text = no_error(world)
        assert "Устройств: </b>4" in text and "Подписка #1" in text
        assert f"{WARN_FEWER} 4." in text and WARN_NO_REFUND in text
        await pay_checkout(world)
        sub = await subscription(world, sid)
        assert (sub.device_limit, sub.extra_devices) == (4, 0)
    finally:
        await world.close()


async def upgrade_and_downgrade_flow(backend) -> None:
    """«Повысить тариф» pays the difference; «Понизить тариф» goes without payment (spec 4.4)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        sid = await bought(world, "standard")
        await send(world, "/start")
        await tap(world, f"a:upgrade:{sid}")
        text, labels = screen(world)
        assert "📦 Универсальный" in labels and "📦 Стандартный" not in labels
        await press(world, "Универсальный")
        await press(world, await merchant(world))
        text, labels = screen(world)
        assert "🧾 Проверьте заказ" in text, text
        assert render("quote_remaining_term") in text and "Доплата за смену тарифа" in text
        assert "✔️ Создать заказ" in labels
        await pay_checkout(world)
        assert (await subscription(world, sid)).tariff_id == "universal"
        await tap(world, f"a:downgrade:{sid}")
        text, labels = screen(world)
        assert "📦 Стандартный" in labels and "📦 Универсальный" not in labels
        await press(world, "Стандартный")
        text, labels = screen(world)
        assert "🧾 Проверьте заказ" in text and "Итого: </b>0,00 ₽" in text, text
        assert render("checkout_legal") not in text and "✔️ Создать заказ" not in labels
        confirm = await press(world, "Подтвердить")
        after = await subscription(world, sid)
        assert after.tariff_id == "standard"
        # spec 4.4: the new end of the term is shown before the confirmation
        assert f"Срок после операции: </b>{when(after.expires_at)}" in text
        assert "Стандартный" in no_error(world)
        # Telegram repeats the update: the same request key, nothing happens twice.
        await world.app.feed(world.bot, confirm)
        assert (await subscription(world, sid)).tariff_id == "standard"
    finally:
        await world.close()


async def extra_devices_flow(backend) -> None:
    """«Докупить устройство» mid-term: the number, then payment (spec 3.3, 4.4)."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        sid = await bought(world)
        await send(world, "/start")
        await tap(world, f"a:extra_devices:{sid}")
        text, labels = screen(world)
        assert "Сколько устройств докупить?" in text and "Докупить: 1." in text
        assert "➖ Меньше" not in labels
        await press(world, "Больше")
        await press(world, "Продолжить")
        await press(world, await merchant(world))
        text = no_error(world)
        assert "🧾 Проверьте заказ" in text and "Устройств: </b>6" in text
        assert render("quote_remaining_term") in text
        await pay_checkout(world)
        sub = await subscription(world, sid)
        assert (sub.device_limit, sub.extra_devices) == (6, 2)
    finally:
        await world.close()


# Memory


async def test_purchase_with_extra_devices():
    await purchase_with_extra_devices_flow(MemoryScreens())


async def test_renewal_with_fewer_devices():
    await renewal_with_fewer_devices_flow(MemoryScreens())


async def test_upgrade_and_downgrade():
    await upgrade_and_downgrade_flow(MemoryScreens())


async def test_extra_devices():
    await extra_devices_flow(MemoryScreens())


async def test_back_walks_the_steps_and_keeps_the_choice(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await send(world, "/start")
        for label in ("Каталог", "Стандартный", "1 месяц", "Больше", "Продолжить"):
            await press(world, label)
        assert "Способ оплаты" in screen(world)[0]
        await press(world, "Назад")
        assert "Выбрано устройств: 5." in screen(world)[0]
        await press(world, "Назад")
        assert "Выберите период" in screen(world)[0]
        await press(world, "Назад")
        assert "Выберите тариф" in screen(world)[0]
        await press(world, "Назад")
        assert "Меню Example VPN" in screen(world)[0]
    finally:
        await world.close()


async def test_a_reminder_renews_from_the_subscription_card_back(memory_screens):
    world = await open_world(memory_screens, Fixture())
    try:
        await send(world, "/start")
        await tap(world, f"notice:renew:{LIMITED_SID}")
        assert "Выберите период" in no_error(world)
        await press(world, "Назад")
        text, labels = screen(world)
        assert "Стандартный" in text and "🔌 Подключить подписку" in labels
    finally:
        await world.close()


async def test_renewal_defaults_to_the_included_number_when_the_subscription_had_fewer(
    memory_screens,
):
    """The limited subscription has 3 devices, its tariff includes 4: renewal offers 4."""
    world = await open_world(memory_screens, Fixture())
    try:
        await send(world, "/start")
        await tap(world, f"a:renew:{LIMITED_SID}")
        await press(world, "1 месяц")
        text, labels = screen(world)
        assert "Выбрано устройств: 4." in text and "➖ Меньше" not in labels
    finally:
        await world.close()


async def test_a_foreign_subscription_is_not_found(memory_screens):
    world = await open_world(memory_screens, Fixture())
    try:
        await send(world, "/start")
        for action in ("renew", "upgrade", "downgrade", "extra_devices"):
            await tap(world, f"a:{action}:no-such-subscription")
            assert "Страница не найдена" in screen(world)[0], action
    finally:
        await world.close()


def tariffs_with(**devices) -> tuple:
    standard, universal = TARIFFS
    return (replace(standard, devices=DeviceTerms(**devices)), universal)


async def test_a_tariff_without_extra_devices_has_no_device_step():
    world = await open_world(
        memory_backend(tariffs=tariffs_with(included=4)), Fixture(subscriptions=False)
    )
    try:
        await send(world, "/start")
        await press(world, "Каталог")
        await press(world, "Стандартный")
        assert "4 устройства включено." in screen(world)[0]
        await press(world, "1 месяц")
        assert "Способ оплаты" in screen(world)[0]
    finally:
        await world.close()


async def test_an_unlimited_tariff_says_so_and_skips_the_device_step():
    world = await open_world(
        memory_backend(tariffs=tariffs_with(included=0)), Fixture(subscriptions=False)
    )
    try:
        await send(world, "/start")
        await press(world, "Каталог")
        await press(world, "Стандартный")
        assert "Без лимита устройств" in screen(world)[0]
        await press(world, "1 месяц")
        assert "Способ оплаты" in screen(world)[0]
    finally:
        await world.close()


async def test_the_device_step_stops_at_the_maximum():
    world = await open_world(
        memory_backend(tariffs=tariffs_with(included=2, extra_price_kop=2_500, max_devices=3)),
        Fixture(subscriptions=False),
    )
    try:
        await send(world, "/start")
        await press(world, "Каталог")
        await press(world, "Стандартный")
        assert "2 устройства включено, +25 ₽/мес за каждое следующее" in screen(world)[0]
        await press(world, "1 месяц")
        await press(world, "Больше")
        text, labels = screen(world)
        assert "Выбрано устройств: 3." in text and "➕ Больше" not in labels
    finally:
        await world.close()


async def test_stars_are_a_method_with_the_total_in_stars(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await send(world, "/start")
        for label in ("Каталог", "Стандартный", "1 месяц", "Продолжить"):
            await press(world, label)
        assert "⭐ Звёзды Telegram" in screen(world)[1]
        await press(world, "Звёзды Telegram")
        text = no_error(world)
        assert "Итого: </b>66 ⭐" in text  # 99 ₽ at 1.5 ₽ a star, rounded up
        data = await checkout_data(world)
        assert data["m"] == "stars" and "mm" not in data
    finally:
        await world.close()


async def test_bonuses_are_offered_before_the_method(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        platform = world.backend.platform
        bonus = JournalEntry(
            journal="bonus",
            kind="referral",
            customer_id=world.seeded.customer_id,
            amount_kop=2_000,
            level=1,
            payment_id="example-payment",
        )
        platform._write_journal(platform.state(world.scope), [bonus])
        await send(world, "/start")
        for label in ("Каталог", "Универсальный", "1 месяц", "Продолжить"):
            await press(world, label)
        text, labels = screen(world)
        assert "💸 Источники оплаты" in text and "Бонусы: 20,00 ₽" in text
        assert labels[:2] == ["💵 Без бонусов", "🪙 Использовать допустимые бонусы"]
        await press(world, "Использовать допустимые бонусы")
        await press(world, "Банковская карта")
        text = no_error(world)
        assert "Бонусы со счёта: </b>-20,00 ₽" in text and "Итого: </b>229,00 ₽" in text
    finally:
        await world.close()


class BelowMinimum:
    """The catalog of a shop whose minimum payment is above any mid-term device purchase."""

    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def quote(self, s, customer_id, request):
        if request.purpose == "extra_devices":
            raise Conflict("Докупка меньше минимального платежа.", "devices_below_minimum")
        return await self.inner.quote(s, customer_id, request)


class BelowMinimumHarness:
    """The memory harness whose catalog refuses every mid-term device purchase."""

    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def backends(self, s):
        built = self.inner.backends(s)
        return replace(built, catalog=BelowMinimum(built.catalog))


async def test_devices_below_the_minimum_payment_are_not_offered():
    backend = MemoryScreens()
    backend.harness = BelowMinimumHarness(backend.harness)
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        sid = await bought(world)
        await send(world, "/start")
        await tap(world, f"a:extra_devices:{sid}")
        await press(world, "Продолжить")
        text, labels = screen(world)
        assert render("devices_below_minimum") in text and "🔄 Продлить" in labels
    finally:
        await world.close()


async def test_a_change_to_fewer_included_devices_warns():
    standard, universal = TARIFFS
    fewer = replace(universal, devices=DeviceTerms(included=2))
    world = await open_world(
        memory_backend(tariffs=(standard, fewer)), Fixture(subscriptions=False)
    )
    try:
        sid = await bought(world, "standard", extra=1)
        await send(world, "/start")
        await tap(world, f"a:upgrade:{sid}")
        await press(world, "Универсальный")
        await press(world, "Банковская карта")
        text = no_error(world)
        assert f"{WARN_FEWER} 2." in text and WARN_NO_REFUND not in text
    finally:
        await world.close()


async def test_a_change_to_an_unlimited_tariff_keeps_it_unlimited_without_a_warning():
    standard, universal = TARIFFS
    unlimited = replace(universal, devices=DeviceTerms(included=0))
    world = await open_world(
        memory_backend(tariffs=(standard, unlimited)), Fixture(subscriptions=False)
    )
    try:
        sid = await bought(world, "standard", extra=1)
        await send(world, "/start")
        await tap(world, f"a:upgrade:{sid}")
        await press(world, "Универсальный")
        await press(world, "Банковская карта")
        text = no_error(world)
        assert "Устройств: </b>Без ограничения" in text and WARN_FEWER not in text
        await pay_checkout(world)
        sub = await subscription(world, sid)
        assert (sub.device_limit, sub.extra_devices) == (0, 0)
        # Back on a limited tariff the limit returns: the bot warns.
        await tap(world, f"a:downgrade:{sid}")
        await press(world, "Стандартный")
        assert f"{WARN_FEWER} 4." in no_error(world)
    finally:
        await world.close()


@pytest.mark.parametrize(
    ("devices", "limit", "warned"),
    [({"included": 4}, 4, True), ({"included": 0}, 0, False)],
    ids=["no-extra-devices", "unlimited"],
)
async def test_a_renewal_on_a_tariff_that_stopped_selling_devices(devices, limit, warned):
    """No device step, so the bot sends no number: the extras the tariff no longer sells go."""
    backend = memory_backend()
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        sid = await bought(world, "standard", extra=2)
        backend.platform.state(world.scope).tariffs = list(tariffs_with(**devices))
        await send(world, "/start")
        await tap(world, f"a:renew:{sid}")
        await press(world, "1 месяц")
        await press(world, "Банковская карта")
        text = no_error(world)
        assert (f"{WARN_FEWER} {limit}." in text) is warned
        assert (WARN_NO_REFUND in text) is warned
        await pay_checkout(world)
        sub = await subscription(world, sid)
        assert (sub.device_limit, sub.extra_devices) == (limit, 0)
    finally:
        await world.close()


async def test_a_free_extra_device_price_is_not_a_device_sale(memory_screens):
    """A price of 0 sells nothing (the engine's `sells_devices`), even with stars only."""
    standard, universal = TARIFFS
    stars_only = tuple(replace(o, price_kop=None, price_stars=70) for o in standard.options)
    free = replace(standard, options=stars_only, devices=DeviceTerms(included=4, extra_price_kop=0))
    world = await open_world(
        memory_backend(tariffs=(free, universal)), Fixture(subscriptions=False)
    )
    try:
        await send(world, "/start")
        await press(world, "Каталог")
        await press(world, "Стандартный")
        assert "4 устройства включено." in no_error(world)
        await press(world, "1 месяц")
        assert "Способ оплаты" in no_error(world)
    finally:
        await world.close()


async def test_device_numbers_beyond_the_port_limit_are_not_found(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await send(world, "/start")
        await press(world, "Каталог")
        await press(world, "Стандартный")
        await press(world, "1 месяц")
        entry = next(e for e in (await world.menu()).values() if e["a"] == "precheck")
        with pytest.raises(NotFound):
            purchase.Draft.of({**entry["d"], "x": 100})
        assert purchase.Draft.of({**entry["d"], "x": 99}).extra == 99
    finally:
        await world.close()


async def test_an_expired_subscription_offers_no_tariff_change(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        sid = await bought(world, "standard")
        await world.harness.advance(timedelta(days=31))  # the 30 days are over
        assert (await subscription(world, sid)).status == "expired"
        await send(world, "/start")
        await tap(world, f"a:upgrade:{sid}")
        text, labels = screen(world)
        assert render("catalog_empty") in text and "📦 Универсальный" not in labels
    finally:
        await world.close()


async def test_a_tariff_without_a_ruble_price_is_not_sold_by_link():
    """Spec 4.4: payment by link needs a ruble price of the tariff, also for extra devices."""
    backend = memory_backend()
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        sid = await bought(world, "standard")
        standard, universal = TARIFFS
        stars_only = tuple(replace(o, price_kop=None, price_stars=70) for o in standard.options)
        state = backend.platform.state(world.scope)
        state.tariffs = [replace(standard, options=stars_only), universal]
        await send(world, "/start")
        await tap(world, f"a:extra_devices:{sid}")
        await press(world, "Продолжить")
        text, labels = screen(world)
        assert "Способ оплаты" in text, text
        assert await merchant(world) not in labels and "⭐ Звёзды Telegram" in labels
    finally:
        await world.close()


async def test_without_documents_the_order_asks_no_consent(memory_screens):
    """Plan 10.13 item 2: a shop without documents sells without the consent line."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await send(world, "/start")
        for label in ("Каталог", "Стандартный", "1 месяц", "Продолжить"):
            await press(world, label)
        memory_screens.platform.state(world.scope).legal = None
        await press(world, await merchant(world))
        text, labels = screen(world)
        assert "🧾 Проверьте заказ" in text, text
        assert render("checkout_legal") not in text and "✔️ Создать заказ" in labels
        assert "📄 Пользовательское соглашение" not in labels
    finally:
        await world.close()


async def test_closed_sales_show_no_tariffs(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False, sales_open=False))
    try:
        await send(world, "/start")
        await press(world, "Каталог")
        text, labels = screen(world)
        assert render("catalog_empty") in text and labels == ["⬅️ Назад", "🏠 Главное меню"]
    finally:
        await world.close()


# The line of a tariff's devices (spec 3.3); stars use the shop's rate (money)


def texts(key, **params):
    return render(key, params)


@given(
    included=st.integers(min_value=1, max_value=99),
    price=st.integers(min_value=1, max_value=10_000_000),
    rate=st.decimals(min_value=Decimal("0.01"), max_value=Decimal("1000"), places=2),
)
def test_device_price_in_stars_is_rounded_up_to_a_whole_star(included, price, rate):
    line = purchase.devices_line(
        texts, DeviceTerms(included=included, extra_price_kop=price), stars_rate=rate
    )
    stars = int(line.split("+", 1)[1].split(" ⭐", 1)[0])
    exact = Decimal(price) / (rate * 100)
    assert stars >= 1 and stars - 1 < exact <= stars


@given(
    included=st.integers(min_value=1, max_value=99),
    price=st.integers(min_value=1, max_value=10_000_000),
)
def test_device_price_in_rubles_is_the_tariff_price(included, price):
    line = purchase.devices_line(texts, DeviceTerms(included=included, extra_price_kop=price))
    shown = line.split("+", 1)[1].split(" ₽", 1)[0].replace(" ", "").replace(",", ".")
    assert Decimal(shown) * 100 == price
    assert line.startswith(f"{included} ")


@pytest.mark.parametrize(
    ("included", "word"),
    [
        (1, "устройство"),
        (2, "устройства"),
        (4, "устройства"),
        (5, "устройств"),
        (11, "устройств"),
        (12, "устройств"),
        (14, "устройств"),
        (21, "устройство"),
        (22, "устройства"),
        (25, "устройств"),
    ],
)
def test_the_device_word_agrees_with_the_number(included, word):
    with_extra = purchase.devices_line(texts, DeviceTerms(included=included, extra_price_kop=5_000))
    assert with_extra == f"{included} {word} включено, +50 ₽/мес за каждое следующее."
    only = purchase.devices_line(texts, DeviceTerms(included=included))
    assert only == f"{included} {word} включено."


def test_devices_below_the_minimum_say_to_add_them_at_renewal():
    assert render("devices_below_minimum", {}) == (
        "Сумма докупки меньше минимального платежа. Добавить устройства можно при продлении."
    )


def test_devices_text_has_the_word_and_devices_is_the_bare_number():
    terms = DeviceTerms(included=4, extra_price_kop=5_000)
    overrides = {
        "tariff_devices_extra": "Устройств: {devices}. {devices_text} в тарифе, далее +{amount}.",
        "tariff_devices_included": "Устройств: {devices}. {devices_text} в тарифе.",
    }

    def overridden(key, **params):
        return render(key, params, overrides)

    assert purchase.devices_line(overridden, terms) == (
        "Устройств: 4. 4 устройства в тарифе, далее +50 ₽."
    )
    assert purchase.devices_line(overridden, DeviceTerms(included=1)) == (
        "Устройств: 1. 1 устройство в тарифе."
    )


def test_an_old_override_with_devices_in_the_tariff_line_is_shown_as_written():
    # Before `devices_text`, `devices` was the only placeholder here; such an override keeps
    # validating and shows the bare number instead of falling back or doubling the word.
    old = {"tariff_devices_extra": "{devices} включено, +{amount}/мес за каждое следующее."}
    assert validate_override("tariff_devices_extra", old["tariff_devices_extra"])
    line = purchase.devices_line(
        lambda key, **params: render(key, params, old),
        DeviceTerms(included=4, extra_price_kop=5_000),
    )
    assert line == "4 включено, +50 ₽/мес за каждое следующее."


# One Telegram invoice of stars (review of 035fed4)


def _standard_in_stars(price_stars: int):
    """«Стандартный» with an owner-set stars price of `price_stars` for every period."""
    standard, universal = TARIFFS
    options = tuple(replace(o, price_stars=price_stars) for o in standard.options)
    return (replace(standard, options=options), universal)


async def _to_methods(world: World) -> None:
    await send(world, "/start")
    for name in ("Каталог", "Стандартный", "1 месяц", "Продолжить"):
        await press(world, name)


@pytest.mark.parametrize("price_stars, offered", [(100_000, True), (100_001, False)])
async def test_stars_are_offered_for_an_order_of_one_invoice_at_most(price_stars, offered):
    """Telegram takes at most 100 000 stars in one invoice; `Payments.open` refuses more, so
    the method step does not offer stars then and says why."""
    world = await open_world(
        memory_backend(tariffs=_standard_in_stars(price_stars)), Fixture(subscriptions=False)
    )
    try:
        await _to_methods(world)
        text, labels = screen(world)
        no_error(world)
        assert ("⭐ Звёзды Telegram" in labels) is offered, labels
        assert await merchant(world) in labels, labels
        limit = render("payment_stars_limit", {"limit": "100 000 ⭐", "stars": "100 001 ⭐"})
        assert (limit in text) is not offered, text
        assert TEXTS["payment_methods_none"].default not in text, text
    finally:
        await world.close()


async def test_a_stale_stars_button_above_one_invoice_goes_back_to_the_methods():
    """The order grew above one invoice of stars after the method step: «Звёзды Telegram»
    leads back to the method step, without stars and with the reason, not to a quote whose
    «Создать заказ» is always refused."""
    world = await open_world(
        memory_backend(tariffs=_standard_in_stars(100_000)), Fixture(subscriptions=False)
    )
    try:
        await _to_methods(world)
        data, message_id = world.session.find("Звёзды Telegram")
        world.backend.platform.state(world.scope).tariffs = _standard_in_stars(100_001)
        await world.app.feed(world.bot, callback_update(world, data, message_id))
        text, labels = screen(world)
        no_error(world)
        assert "⭐ Звёзды Telegram" not in labels and await merchant(world) in labels, labels
        assert not any("Создать заказ" in label for label in labels), labels
        limit = render("payment_stars_limit", {"limit": "100 000 ⭐", "stars": "100 001 ⭐"})
        assert limit in text, text
    finally:
        await world.close()


async def test_stars_only_above_one_invoice_say_why_and_not_temporarily():
    """With stars the only way to pay and the order above one invoice, the step says so
    instead of «Способы оплаты временно недоступны»."""
    standard, universal = _standard_in_stars(100_001)
    options = tuple(replace(o, price_kop=None) for o in standard.options)
    world = await open_world(
        memory_backend(tariffs=(replace(standard, options=options), universal)),
        Fixture(subscriptions=False),
    )
    try:
        await _to_methods(world)
        text, labels = screen(world)
        no_error(world)
        assert not any("Звёзды" in label for label in labels), labels
        assert render("payment_stars_limit", {"limit": "100 000 ⭐", "stars": "100 001 ⭐"}) in text
        assert TEXTS["payment_methods_none"].default not in text, text
        assert TEXTS["payment_methods_other_none"].default in text, text
    finally:
        await world.close()
