"""Row 3.5 on the core app: the order, pay by link, «Проверить оплату» and the stars invoice.

The `*_flow` functions take any `ScreenBackend`; tests/standalone/screens runs them on Postgres.
Every order starts at «Создать заказ» of the quote screen, so the payment is the one the screens
built: nothing of it comes from the button but the quote id, the method and the request key.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from aiogram.fsm.storage.base import StorageKey
from aiogram.methods import AnswerPreCheckoutQuery, SendInvoice

from vless_shopbot_core.bot.support import ICON_WRITE
from vless_shopbot_core.conversations import STATE_KEY
from vless_shopbot_core.texts import TEXTS

from .fixture import FIRST_NAME, UID, Fixture
from .runner import DATE, World, callback_update, open_world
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


# Telegram payment updates (spec 4.5)


def _from(user: int) -> dict:
    return {"id": user, "is_bot": False, "first_name": FIRST_NAME}


def pre_checkout_update(
    world: World, payload: str, amount: int, *, user: int = UID, currency: str = "XTR"
) -> dict:
    update_id = next(world.update_ids)
    query = {
        "id": f"pcq-{update_id}",
        "from": _from(user),
        "currency": currency,
        "total_amount": amount,
        "invoice_payload": payload,
    }
    return {"update_id": update_id, "pre_checkout_query": query}


def _payment_message(world: World, field: str, payload: str, amount: int, charge: str) -> dict:
    payment = {
        "currency": "XTR",
        "total_amount": amount,
        "invoice_payload": payload,
        "telegram_payment_charge_id": charge,
    }
    if field == "successful_payment":
        payment["provider_payment_charge_id"] = ""
    return {
        "update_id": next(world.update_ids),
        "message": {
            "message_id": world.session.last_message_id() + 1,
            "date": DATE,
            "chat": {"id": UID, "type": "private"},
            "from": _from(UID),
            field: payment,
        },
    }


def paid_update(world: World, payload: str, amount: int, charge: str = "stxExample1") -> dict:
    return _payment_message(world, "successful_payment", payload, amount, charge)


def refunded_update(world: World, payload: str, amount: int, charge: str = "stxExample1") -> dict:
    return _payment_message(world, "refunded_payment", payload, amount, charge)


def answers(world: World) -> list[AnswerPreCheckoutQuery]:
    return [call for call in world.session.calls if isinstance(call, AnswerPreCheckoutQuery)]


async def stars_order(world: World):
    """A pending stars order made through the screens; its payment."""
    await to_quote(world, "Звёзды Telegram")
    await press(world, "Создать заказ")
    return await latest_payment(world)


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


async def stars_payment_flow(backend) -> None:
    """Spec 4.5: pre_checkout ok after `stars.scan` is queued, the payment is recorded once."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        payment = await stars_order(world)
        await world.app.feed(
            world.bot, pre_checkout_update(world, payment.id, payment.amount_stars)
        )
        [answer] = answers(world)
        assert answer.ok and answer.error_message is None
        scans = [job for job in await world.harness.jobs(world.scope) if job.kind == "stars_scan"]
        assert [job.payment_id for job in scans] == [payment.id]
        assert scans[0].run_at == ports(world).clock.now() + timedelta(minutes=10)
        paid = paid_update(world, payment.id, payment.amount_stars)
        await world.app.feed(world.bot, paid)
        text = no_error(world)
        assert any(done in text for done in PAID), text
        [sub] = await subscriptions(world)
        # Telegram repeats the update (our 500, a retry): nothing is credited twice.
        await world.app.feed(world.bot, paid)
        assert any(done in no_error(world) for done in PAID)
        assert await subscriptions(world) == [sub]
        assert (await latest_payment(world)).status == "succeeded"
        # A paid invoice is not charged again.
        await world.app.feed(
            world.bot, pre_checkout_update(world, payment.id, payment.amount_stars)
        )
        assert answers(world)[-1].ok is False
        # The owner returned the stars: the payment is refunded, the term stays (spec 4.5).
        await world.app.feed(world.bot, refunded_update(world, payment.id, payment.amount_stars))
        assert (await latest_payment(world)).status == "refunded"
        assert await subscriptions(world) == [sub]
    finally:
        await world.close()


async def stars_refusals_flow(backend) -> None:
    """Spec 4.5: another amount, currency, payer or payload is refused with the text."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        payment = await stars_order(world)
        stars = payment.amount_stars
        for update in (
            pre_checkout_update(world, payment.id, stars + 1),
            pre_checkout_update(world, payment.id, stars - 1),
            pre_checkout_update(world, payment.id, stars, currency="RUB"),
            pre_checkout_update(world, payment.id, stars, user=UID + 1),
            pre_checkout_update(world, "pay-unknown", stars),
        ):
            await world.app.feed(world.bot, update)
        refused = TEXTS["stars_checkout_refused"].default
        assert [(a.ok, a.error_message) for a in answers(world)] == [(False, refused)] * 5
        assert not [
            job for job in await world.harness.jobs(world.scope) if job.kind == "stars_scan"
        ]
        assert (await latest_payment(world)).status == "pending"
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


async def test_stars_payment(memory_screens):
    await stars_payment_flow(memory_screens)


async def test_stars_refusals(memory_screens):
    await stars_refusals_flow(memory_screens)


async def test_an_expired_stars_invoice_is_refused(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        payment = await stars_order(world)
        await world.harness.advance(payment.expires_at - ports(world).clock.now())
        await world.app.feed(
            world.bot, pre_checkout_update(world, payment.id, payment.amount_stars)
        )
        assert answers(world)[-1].ok is False
    finally:
        await world.close()


async def test_a_stars_invoice_is_refused_once_the_bot_stops_selling(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        payment = await stars_order(world)
        await world.harness.close_sales(world.scope)
        await world.app.feed(
            world.bot, pre_checkout_update(world, payment.id, payment.amount_stars)
        )
        assert answers(world)[-1].ok is False
    finally:
        await world.close()


async def test_a_payment_after_our_cancel_is_still_recorded(memory_screens):
    """Spec 4.5: Telegram already took the stars, so `successful_payment` always counts."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        payment = await stars_order(world)
        await world.harness.cancel_payment(world.scope, payment.id)
        await world.app.feed(world.bot, paid_update(world, payment.id, payment.amount_stars))
        assert any(done in no_error(world) for done in PAID)
        assert len(await subscriptions(world)) == 1
    finally:
        await world.close()


async def test_a_stars_payment_that_cannot_be_recorded_alerts_the_owner(memory_screens):
    """Spec 4.5: Telegram took the stars; a permanent refusal must reach the owner."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await send(world, "/start")
        await world.app.feed(world.bot, paid_update(world, "pay-unknown", 50))
        sent = await world.harness.sent(world.scope)
        assert [(item.to, item.text) for item in sent] == [("owner", "operations_attention")]
    finally:
        await world.close()


# Commands (spec 8.3, 8.6, 8.7)


async def paysupport_flow(backend) -> None:
    """`/paysupport`: refunds by the agreement's section, stars back as stars, a ticket."""
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await send(world, "/paysupport")
        text, labels = screen(world)
        refund = (await ports(world).legal.current(world.scope)).refund_url
        assert f'<a href="{refund}">«Возвраты»</a>' in text, text
        assert labels[0] == f"{ICON_WRITE} {TEXTS['button_support_write'].default}"
    finally:
        await world.close()


async def documents_commands_flow(backend) -> None:
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        legal = await ports(world).legal.current(world.scope)
        for command in ("/terms", "/privacy"):
            await send(world, command)
            text, labels = screen(world)
            assert TEXTS["documents_body"].default in text, text
            urls = [
                button.url
                for row in world.session.calls[-1].reply_markup.inline_keyboard
                for button in row
                if button.url
            ]
            assert urls == [legal.terms.url, legal.policy.url, legal.refund_url]
    finally:
        await world.close()


async def test_paysupport(memory_screens):
    await paysupport_flow(memory_screens)


async def test_documents_commands(memory_screens):
    await documents_commands_flow(memory_screens)


async def test_paysupport_names_stars_only_when_the_bot_takes_them(memory_screens):
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        stars = TEXTS["paysupport_stars"].default
        await send(world, "/paysupport")
        assert stars in screen(world)[0]
        state = memory_screens.platform.state(world.scope)
        state.stored = {**state.stored, "payments": {**state.stored.get("payments", {})}}
        state.stored["payments"]["stars_enabled"] = False
        state.revision += 1
        await send(world, "/paysupport")
        assert stars not in screen(world)[0]
    finally:
        await world.close()


async def test_commands_without_documents(memory_screens):
    """Plan 10.13 item 2: standalone may have no documents yet; the commands still answer."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        memory_screens.platform.state(world.scope).legal = None
        unavailable = TEXTS["documents_unavailable"].default
        for command in ("/paysupport", "/terms", "/privacy"):
            await send(world, command)
            assert unavailable in no_error(world)
    finally:
        await world.close()
