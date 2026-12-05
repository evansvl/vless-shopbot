"""Row 3.5 on the core app: the order, pay by link, «Проверить оплату» and the stars invoice.

The `*_flow` functions take any `ScreenBackend`; tests/standalone/screens runs them on Postgres.
Every order starts at «Создать заказ» of the quote screen, so the payment is the one the screens
built: nothing of it comes from the button but the quote id, the method and the request key.
"""

from __future__ import annotations

from dataclasses import replace

from aiogram.fsm.storage.base import StorageKey
from aiogram.methods import SendInvoice

from vless_shopbot_core.conversations import STATE_KEY
from vless_shopbot_core.texts import TEXTS

from .fixture import UID, Fixture
from .runner import World, callback_update, open_world
from .test_info_promo import ports, press, screen, send
from .test_purchase import merchant, no_error

PAID = (TEXTS["order_paid_ready"].default, TEXTS["order_paid_pending"].default)
WAITING = "Состояние: Ожидает оплаты"


# Helpers


async def to_quote(world: World, method: str | None = None) -> None:
    """From /start to the quote of a new standard subscription for a month."""
    await send(world, "/start")
    for label in ("Каталог", "Стандартный", "1 месяц", "Продолжить"):
        await press(world, label)
    await press(world, method or await merchant(world))
    no_error(world)


def invoices(world: World) -> list[SendInvoice]:
    return [call for call in world.session.calls if isinstance(call, SendInvoice)]


async def subscriptions(world: World) -> list:
    return await ports(world).subscriptions.list(world.scope, world.seeded.customer_id)


async def latest_payment(world: World):
    payment_id = await world.backend.latest_payment_id(world.scope)
    assert payment_id is not None
    payment = await ports(world).payments.for_payer(world.scope, payment_id, UID)
    assert payment is not None
    return payment


# Flows for every backend


async def link_order_flow(backend) -> None:
    """Spec 4.5: the order, its link, a check before and after the provider is paid."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await to_quote(world)
        create = await press(world, "Создать заказ")
        text, labels = screen(world)
        payment = await latest_payment(world)
        assert f"Заказ: {payment.id}" in text and WAITING in text, text
        assert payment.method == "merchant" and payment.status == "pending"
        assert labels[:4] == [
            "✔️ Оплатить",
            "🔄 Проверить оплату",
            "💬 Поддержка по заказу",
            "🗂 Мои подписки",
        ]
        # The same update again (Telegram repeats it) and a second tap show the same order.
        await world.app.feed(world.bot, create)
        await press(world, "Создать заказ", last_screen=False)
        assert (await latest_payment(world)).id == payment.id
        assert f"Заказ: {payment.id}" in no_error(world)
        await press(world, "Проверить оплату")
        assert WAITING in no_error(world)
        await world.harness.provider_paid(world.scope, payment.id)
        await press(world, "Проверить оплату")
        text, labels = screen(world)
        assert any(paid in text for paid in PAID), text
        assert "✔️ Оплатить" not in labels and "🔄 Проверить оплату" not in labels
        assert (await latest_payment(world)).status == "succeeded"
        # A late tap of the old check and of «Создать заказ» credit nothing more.
        await press(world, "Создать заказ", last_screen=False)
        assert any(paid in no_error(world) for paid in PAID)
        assert len(await subscriptions(world)) == 1
    finally:
        await world.close()


async def stars_order_flow(backend) -> None:
    """Spec 4.5: the order says the invoice was sent; the invoice asks the quote's stars."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await to_quote(world, "Звёзды Telegram")
        quoted = screen(world)[0].split("Итого: </b>", 1)[1].split(" ⭐", 1)[0]
        await press(world, "Создать заказ")
        text, labels = screen(world)
        payment = await latest_payment(world)
        assert payment.method == "stars" and payment.amount_stars == int(quoted)
        assert TEXTS["stars_invoice"].default.format(stars=quoted) in text, text
        assert labels[:2] == ["💬 Поддержка по заказу", "🗂 Мои подписки"]
        [invoice] = invoices(world)
        assert invoice.chat_id == UID and invoice.payload == payment.id
        assert invoice.currency == "XTR" and invoice.provider_token == ""
        assert [price.amount for price in invoice.prices] == [int(quoted)]
        rows = invoice.reply_markup.inline_keyboard
        assert rows[0][0].pay and rows[0][0].text == f"Оплатить {quoted} ⭐"
        assert [row[0].text for row in rows[1:]] == [
            "📄 Пользовательское соглашение",
            "🔒 Политика конфиденциальности",
        ]
        assert len(invoice.title) <= 32 and invoice.description == f"Оплата заказа {payment.id}"
    finally:
        await world.close()


# Memory


async def test_link_order(memory_screens):
    await link_order_flow(memory_screens)


async def test_stars_order(memory_screens):
    await stars_order_flow(memory_screens)


async def test_a_check_of_another_customers_payment_is_not_found(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await to_quote(world)
        await press(world, "Создать заказ")
        payment = await latest_payment(world)
        await world.harness.set_payer(world.scope, payment.id, UID + 1)
        await world.harness.provider_paid(world.scope, payment.id)
        data = f"a:check_payment:{payment.id}"
        await world.app.feed(world.bot, callback_update(world, data, 1))
        assert TEXTS["not_found_title"].default in screen(world)[0]
        assert (await latest_payment_of(world, payment.id)).status == "pending"
    finally:
        await world.close()


async def latest_payment_of(world: World, payment_id: str):
    return await ports(world).payments.for_payer(world.scope, payment_id, UID + 1)


async def test_an_expired_stars_order_sends_no_invoice(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await to_quote(world, "Звёзды Telegram")
        create = await press(world, "Создать заказ")
        assert len(invoices(world)) == 1
        payment = await latest_payment(world)
        # The invoice ran out (60 minutes) while the menu is still fresh (15 minutes).
        row = world.backend.platform.state(world.scope).payments[payment.id]
        row.payment = replace(row.payment, expires_at=ports(world).clock.now())
        await world.app.feed(world.bot, create)
        assert len(invoices(world)) == 1
        assert "Состояние: Срок истёк" in no_error(world)
    finally:
        await world.close()


async def test_a_checkout_button_for_another_quote_opens_nothing(memory_screens):
    """Only a stored quote of this customer becomes an order: the port checks the id."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await to_quote(world)
        key = StorageKey(bot_id=world.bot.id, chat_id=UID, user_id=UID)
        data = await world.app.storage.get_data(key)
        for entry in data[STATE_KEY]["menu"].values():
            if entry["a"] == "checkout":
                entry["d"]["q"] = "quote-of-someone-else"
        await world.app.storage.set_data(key, data)
        await press(world, "Создать заказ")
        assert TEXTS["not_found_title"].default in screen(world)[0]
        assert await world.backend.latest_payment_id(world.scope) is None
        assert invoices(world) == []
    finally:
        await world.close()
