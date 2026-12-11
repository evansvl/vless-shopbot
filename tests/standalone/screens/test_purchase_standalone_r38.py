"""Row 3.8: rules of the old bot's checkout and order tests on standalone Postgres.

Each test names the old test it replaces in its docstring (tests/retired_tests.toml, gap 4a).
What only the standalone store can do is checked here: disabled and hidden products, provider
review states, engine versions of a subscription, the provider transport.
"""

from __future__ import annotations

import re
from decimal import Decimal

import pytest
from core.screens.fixture import Fixture
from core.screens.runner import callback_update, open_world
from core.screens.test_info_promo import ports, press, screen, send
from core.screens.test_payments import latest_payment, to_quote
from core.screens.test_purchase import bought, checkout_data, merchant, no_error, tap

from shop_bot.port.models import Checkout
from shop_bot.standalone.store.catalog import CORE_KEY, quote_from_json
from vless_shopbot_core.texts import TEXTS
from vless_shopbot_infrastructure.db import Account, Order, Product
from vless_shopbot_infrastructure.db import Quote as QuoteRow
from vless_shopbot_infrastructure.db import Subscription as SubscriptionRow

from ..hooks import payments as hooks

UNAVAILABLE = TEXTS["product_unavailable_title"].default
STALE = TEXTS["stale_title"].default
FAILED = TEXTS["order_status_failed"].default
LINK_LATER = TEXTS["order_link_pending"].default


def raw(world):
    return world.backend.harness.shop(world.scope)


def pay_buttons(world) -> list[str]:
    return [label for label in screen(world)[1] if "Оплатить" in label]


@pytest.mark.parametrize("state", ["disabled", "hidden"])
async def test_an_old_tariff_button_of_a_withdrawn_product_opens_no_periods(
    standalone_screens, state
):
    """test_old_product_button_never_opens_periods_for_unavailable_lot[disabled], [hidden]: a
    product switched off or hidden from the bot after the catalog screen: its old button says
    «Тариф недоступен» and offers the catalog, no period."""
    world = await open_world(standalone_screens, Fixture(subscriptions=False))
    try:
        await send(world, "/start")
        await press(world, "Каталог")
        data, message_id = world.session.find("Стандартный")
        with raw(world).db.transaction() as session:
            product = session.get(Product, "standard")
            if state == "disabled":
                product.available = False
            else:
                product.presentation = {**product.presentation, "visible_bot": False}
        await world.app.feed(world.bot, callback_update(world, data, message_id))
        text, labels = screen(world)
        assert UNAVAILABLE in text, text
        assert labels == ["⬅️ Назад", "🏠 Главное меню"], labels
        assert not any(e["a"] == "device_count" for e in (await world.menu()).values())
        await press(world, "Назад")
        text, labels = screen(world)
        assert "Выберите тариф" in text and "📦 Стандартный" not in labels, labels
    finally:
        await world.close()


@pytest.mark.parametrize("review", ["provider_review", "reconciliation_required", "refund_review"])
async def test_an_order_under_review_offers_no_link(standalone_screens, review):
    """test_terminal_or_review_order_never_announces_future_checkout_link[*-
    reconciliation_required], [*-refund_review]: an unpaid order the provider or the engine
    sent to review shows neither «Оплатить» nor «пришлём»; the order itself stays as it was."""
    world = await open_world(standalone_screens, Fixture(subscriptions=False))
    try:
        await to_quote(world)
        await press(world, "Создать заказ")
        assert pay_buttons(world), screen(world)
        payment = await latest_payment(world)
        with raw(world).db.transaction() as session:
            if review == "provider_review":
                # What `port.payments.apply` does on a provider «review» or «locked» event.
                checkout = session.get(Checkout, payment.id)
                checkout.review, checkout.state = True, "manual_review"
            else:
                session.get(Order, payment.id).status = review
        # The order as the customer opens it again: «Проверить оплату» under the old link.
        await press(world, "Проверить оплату")
        text = no_error(world)
        assert not pay_buttons(world), screen(world)
        assert LINK_LATER not in text and "пришлём" not in text, text
        assert "Проверить оплату" not in "".join(screen(world)[1])
        assert FAILED in text, text
        found = await ports(world).payments.for_payer(world.scope, payment.id, 101)
        assert found is not None and found.confirmation_url is None
        with raw(world).db.transaction() as session:
            order = session.get(Order, payment.id)
            assert order.status == ("awaiting_payment" if review == "provider_review" else review)
    finally:
        await world.close()


@pytest.mark.parametrize("state", ["canceled", "expired"])
async def test_a_cancelled_or_expired_invoice_offers_no_link(standalone_screens, state):
    """test_terminal_or_review_order_never_announces_future_checkout_link[*-canceled],
    [*-expired] on the store: the checkout keeps its old link, the order shows none."""
    world = await open_world(standalone_screens, Fixture(subscriptions=False))
    try:
        await to_quote(world)
        await press(world, "Создать заказ")
        payment = await latest_payment(world)
        with raw(world).db.transaction() as session:
            checkout = session.get(Checkout, payment.id)
            assert checkout.url
            checkout.state = state
        calls = len(raw(world).providers.calls)
        await press(world, "Создать заказ", last_screen=False)
        text = no_error(world)
        assert not pay_buttons(world) and LINK_LATER not in text, text
        assert "Отменено" in text, text
        assert len(raw(world).providers.calls) == calls
    finally:
        await world.close()


async def test_a_failed_provider_shows_no_link_and_is_not_asked_again(standalone_screens):
    """test_bot_payment_failure_preserves_order_without_retrying_invoice[unknown]: the provider
    failed to make the link; the order shows none, and showing it again does not ask the
    provider again. The order stays unpaid."""
    world = await open_world(standalone_screens, Fixture(subscriptions=False))
    try:
        await to_quote(world)
        shop = raw(world)
        hooks.providers(shop).fail = True
        await press(world, "Создать заказ")
        payment = await latest_payment(world)
        text = no_error(world)
        assert not pay_buttons(world) and LINK_LATER not in text, text
        calls = len(shop.providers.calls)
        for _ in range(2):
            await press(world, "Создать заказ", last_screen=False)
            assert not pay_buttons(world), screen(world)
        assert len(shop.providers.calls) == calls
        with shop.db.transaction() as session:
            assert session.get(Order, payment.id).status == "awaiting_payment"
            assert session.get(Order, payment.id).fulfilled_at is None
    finally:
        await world.close()


async def test_a_quote_made_stale_by_a_subscription_change_is_refused(standalone_screens):
    """test_backend_stale_quote_rejected_and_bot_shows_error: a renewal quote, then the
    subscription changes; «Создать заказ» of the old quote shows the refusal, no payment."""
    world = await open_world(standalone_screens, Fixture(subscriptions=False))
    try:
        sid = await bought(world)
        paid = await world.backend.latest_payment_id(world.scope)
        await send(world, "/start")
        await tap(world, f"a:renew:{sid}")
        await press(world, "1 месяц")
        await press(world, "Продолжить")
        await press(world, await merchant(world))
        no_error(world)
        with raw(world).db.transaction() as session:
            session.get(SubscriptionRow, sid).version += 1
        await press(world, "Создать заказ")
        text, labels = screen(world)
        assert STALE in text, text
        assert not pay_buttons(world), labels
        assert await world.backend.latest_payment_id(world.scope) == paid
    finally:
        await world.close()


def _rubles(text: str, name: str) -> int | None:
    found = re.search(rf"{name}: </b>(-?)([\d ]+),(\d\d) ₽", text)
    if found is None:
        return None
    value = int(found.group(2).replace(" ", "")) * 100 + int(found.group(3))
    return -value if found.group(1) else value


async def test_bonuses_above_the_cap_show_the_capped_engine_quote(standalone_screens):
    """test_bot_bonus_redemption_is_calculated_by_shared_service on the engine: with more
    bonuses than the cap lets the order take, «Бонусы со счёта» and «Итого» are the engine's
    capped quote."""
    world = await open_world(standalone_screens, Fixture(subscriptions=False))
    try:
        await world.harness.store_raw_setting(world.scope, "referrals.bonus_cap", 50)
        with raw(world).db.transaction() as session:
            account = session.get(Account, int(world.seeded.customer_id))
            account.bonus_balance = Decimal("1000.00")
        await send(world, "/start")
        for label in ("Каталог", "Универсальный", "1 месяц", "Продолжить"):
            await press(world, label)
        await press(world, "Использовать допустимые бонусы")
        await press(world, await merchant(world))
        text = no_error(world)
        bonus, total = _rubles(text, "Бонусы со счёта"), _rubles(text, "Итого")
        assert bonus is not None and total is not None, text
        price = _rubles(text, "Стоимость")
        assert price == 24_900, text
        # 50 % of 249,00 ₽, far below the 1 000,00 ₽ of bonuses on the account.
        assert (bonus, total) == (-12_450, 12_450), text
        # The engine's own quote behind the button: the screen shows its amounts.
        quote_id = (await checkout_data(world))["q"]
        with raw(world).db.transaction() as session:
            core = session.get(QuoteRow, quote_id).snapshot[CORE_KEY]
        quote = quote_from_json(core)
        assert (-bonus, total) == (quote.bonus_kop, quote.total_kop)
    finally:
        await world.close()
