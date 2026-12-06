"""Row 3.11 on the core app: the referral section, payout details and withdrawal (spec 4.14).

The `*_flow` functions take any `ScreenBackend`;
tests/standalone/screens/test_referrals_standalone.py runs them on Postgres. The rest checks
what only the memory backend can arrange: a negative balance, a bot without a username.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import timedelta

import pytest
from aiogram.fsm.storage.base import StorageKey
from aiogram.methods import DeleteMessage
from aiogram.types import User

from vless_shopbot_core.callbacks import stable_callback
from vless_shopbot_core.errors import Conflict, TemporaryFailure
from vless_shopbot_core.models import TgUser
from vless_shopbot_core.money.referrals import JournalEntry
from vless_shopbot_core.payout_details import BANK_LIMIT
from vless_shopbot_core.testing.contracts._support import withdraw
from vless_shopbot_core.testing.fakes import MemoryPlatform
from vless_shopbot_core.texts import render

from .fixture import BOT_USERNAME, UID, Fixture, MemoryScreens
from .runner import World, callback_update, message_update, open_world
from .test_info_promo import memory_backend, ports, press, screen, send

CARD = "4111 1111 1111 1111"  # a test card number (Luhn-valid, not a real card)
GUIDE = render("referral_guide")
NOT_FOUND = render("not_found_title")


# Helpers


async def ref_code(world: World) -> str:
    info = await ports(world).referrals.info(world.scope, world.seeded.customer_id)
    return info.ref_code


async def invite(world: World, tg_id: int, code: str) -> str:
    """A new customer who came by the link `ref_<code>`; returns their id."""
    user = TgUser(id=tg_id, first_name="Пример")
    invited = await ports(world).customers.touch(world.scope, user, f"ref_{code}")
    return invited.id


async def setting(world: World, path: str, value: object) -> None:
    await world.harness.store_raw_setting(world.scope, path, value)


async def open_section(world: World, entry: str = "Бонусы") -> tuple[str, list[str]]:
    await send(world, "/start")
    await press(world, entry)
    await press(world, "Реферальная система")
    return screen(world)


async def withdrawal_on(world: World) -> None:
    await setting(world, "referrals.withdrawal.enabled", True)


async def credit(world: World, amount_kop: int) -> None:
    await world.harness.credit_referral(world.scope, world.seeded.customer_id, amount_kop)


def deleted(world: World) -> list[int]:
    """Message ids the bot deleted, in order."""
    return [call.message_id for call in world.session.calls if isinstance(call, DeleteMessage)]


async def details_prompt(world: World, method: str = "Банковская карта") -> None:
    await withdrawal_on(world)
    await open_section(world)
    await press(world, "Привязать счёт")
    await press(world, method)


async def saved(world: World) -> dict[str, str]:
    hints = await ports(world).referrals.payout_details(world.scope, world.seeded.customer_id)
    return {hint.method: hint.hint for hint in hints}


async def balance(world: World) -> int:
    info = await ports(world).referrals.info(world.scope, world.seeded.customer_id)
    return info.referral_balance_kop


async def requested(world: World) -> list[str]:
    """Keys of the owner's notices of new withdrawal requests."""
    sent = await world.harness.sent(world.scope)
    return [m.request_key for m in sent if m.to == "owner" and m.text == "withdrawal_requested"]


async def ready_to_withdraw(world: World, amount_kop: int = 50_000) -> None:
    """Withdrawal on, money on the referral balance and a saved card."""
    await withdrawal_on(world)
    await credit(world, amount_kop)
    customer = world.seeded.customer_id
    await ports(world).referrals.save_payout_details(world.scope, customer, "card", CARD)


def confirm_text(amount: str, method: str = "Банковская карта", hint: str = "•••• 1111") -> str:
    return render("withdraw_confirm", {"amount": amount, "method": method, "details": hint})


async def cancelled_told(world: World) -> int:
    sent = await world.harness.sent(world.scope)
    return sum(1 for m in sent if m.to == "owner" and m.text == "withdrawal_cancelled")


async def decisions_told(world: World) -> list[str]:
    """Texts of decision notices the customer got."""
    sent = await world.harness.sent(world.scope)
    customer = world.seeded.customer_id
    return [m.text for m in sent if m.to == customer and m.request_key.startswith("withdrawal_")]


async def pending_request(world: World, amount_kop: int = 20_000):
    """A request of `amount_kop` made outside the bot, the section open on it."""
    referrals = ports(world).referrals
    customer = world.seeded.customer_id
    request = await withdraw(referrals, world.scope, customer, "card", amount_kop, "tg:x:w")
    await open_section(world)
    return request


# Flows for every backend


async def section_like_the_old_bot_flow(backend) -> None:
    """One level and rewards as bonuses: the screen of the old bot, the link to copy."""
    world = await open_world(backend, Fixture())
    try:
        text, labels = await open_section(world)
        link = f"https://t.me/{BOT_USERNAME}?start=ref_{await ref_code(world)}"
        assert text == (
            f"<b>🤲 Реферальная система</b>\n\n{GUIDE}\n\n"
            "🏆 <b>Вознаграждение: </b>10%\n\n"
            "👫 <b>Приглашено: </b>0\n\n"
            "💎 <b>Начислено: </b>0,00 ₽\n\n"
            "Друг получит скидку 5% на первую оплату.\n\n"
            f'📨 Личная ссылка приглашения\n<a href="{link}">{link}</a>'
        )
        assert labels == ["Скопировать ссылку", "⬅️ Назад", "🏠 Главное меню"]
        markup = world.session.calls[-1].reply_markup
        assert markup.inline_keyboard[0][0].copy_text.text == link
        await press(world, "Назад")
        assert screen(world)[0].startswith("<b>🎉 Бонусы</b>")
    finally:
        await world.close()


async def three_levels_flow(backend) -> None:
    """Each level with its percent, invited and earned; the total under them."""
    world = await open_world(backend, Fixture())
    try:
        await setting(world, "referrals.levels", "10, 3, 1")
        first = await invite(world, 900_001, await ref_code(world))
        first_code = (await ports(world).referrals.info(world.scope, first)).ref_code
        await invite(world, 900_002, first_code)
        await invite(world, 900_003, first_code)
        text, _ = await open_section(world)
        assert render("referral_levels_guide") in text
        assert "🏆 <b>Уровень 1: </b>10%, приглашено 1, начислено 0,00 ₽" in text
        assert "🏆 <b>Уровень 2: </b>3%, приглашено 2, начислено 0,00 ₽" in text
        assert "🏆 <b>Уровень 3: </b>1%, приглашено 0, начислено 0,00 ₽" in text
        assert "💎 <b>Начислено: </b>0,00 ₽" in text
        assert "Вознаграждение: " not in text
    finally:
        await world.close()


async def withdrawal_block_flow(backend) -> None:
    """Withdrawal on: the referral balance, the saved account and a pending request."""
    world = await open_world(backend, Fixture())
    try:
        await withdrawal_on(world)
        text, labels = await open_section(world)
        assert "💰 <b>Реферальный баланс: </b>0,00 ₽" in text
        assert render("referral_payout_withdrawal") in text
        await credit(world, 50_000)
        referrals = ports(world).referrals
        customer = world.seeded.customer_id
        await referrals.save_payout_details(world.scope, customer, "card", CARD)
        text, _ = await open_section(world, "Профиль")
        assert "💰 <b>Реферальный баланс: </b>500,00 ₽" in text
        assert "🏦 <b>Счета для вывода: </b>Банковская карта · •••• 1111" in text
        request = await withdraw(
            referrals, world.scope, customer, "card", 20_000, "tg:example:withdrawal"
        )
        text, _ = await open_section(world)
        assert "💰 <b>Реферальный баланс: </b>300,00 ₽" in text
        assert (
            render("withdraw_pending", {"amount": "200,00 ₽", "method": "Банковская карта"}) in text
        )
        assert "Куда: Банковская карта, •••• 1111." in text
        assert request.status == "pending"
        await press(world, "Назад")
        assert screen(world)[0].startswith("<b>🎉 Бонусы</b>")
    finally:
        await world.close()


async def leftovers_with_withdrawal_off_flow(backend) -> None:
    """Withdrawal switched off: the balance left stays, new rewards are bonuses."""
    world = await open_world(backend, Fixture())
    try:
        await credit(world, 30_000)
        text, _ = await open_section(world)
        assert "💰 <b>Реферальный баланс: </b>300,00 ₽" in text
        assert render("referral_payout_switched") in text
        assert render("referral_payout_withdrawal") not in text
    finally:
        await world.close()


async def program_off_keeps_only_the_money_flow(backend) -> None:
    """Q1: the program off with money left keeps the section without the link and levels."""
    world = await open_world(backend, Fixture())
    try:
        await credit(world, 30_000)
        await setting(world, "referrals.enabled", False)
        text, labels = await open_section(world)
        assert "💰 <b>Реферальный баланс: </b>300,00 ₽" in text
        assert GUIDE not in text and "Личная ссылка" not in text and "🏆" not in text
        assert "Скопировать ссылку" not in labels
        assert render("referral_program_off") in text
        assert render("referral_payout_switched") not in text
        assert render("referral_payout_withdrawal") not in text
    finally:
        await world.close()


async def entries_come_back_where_they_came_from_flow(backend) -> None:
    world = await open_world(backend, Fixture())
    try:
        await open_section(world, "Профиль")
        await press(world, "Назад")
        assert screen(world)[0].startswith("<b>🪪 Профиль</b>")
        await send(world, "/help")
        await press(world, "Реферальная программа")
        await press(world, "Мои приглашения")
        assert GUIDE in screen(world)[0]
        await press(world, "Назад")
        assert screen(world)[0].startswith("<b>🛟 Реферальная программа</b>")
        stable = callback_update(
            world, stable_callback("referral"), world.session.last_message_id()
        )
        await world.app.feed(world.bot, stable)
        assert GUIDE in screen(world)[0]
    finally:
        await world.close()


async def bind_details_flow(backend) -> None:
    """Method, details in one message, the message deleted after saving, the hint shown."""
    world = await open_world(backend, Fixture())
    try:
        await withdrawal_on(world)
        _, labels = await open_section(world)
        assert "🏦 Привязать счёт" in labels
        await press(world, "Привязать счёт")
        text, labels = screen(world)
        assert render("payout_choose_method") in text
        assert labels[:2] == ["Банковская карта", "СБП"]
        await press(world, "Банковская карта")
        text = screen(world)[0]
        assert render("payout_details_prompt", {"details": render("payout_hint_card")}) in text
        update = message_update(world, CARD)
        await world.app.feed(world.bot, update)
        assert deleted(world) == [update["message"]["message_id"]]
        text = screen(world)[0]
        assert render("payout_details_saved", {"details": "•••• 1111"}) in text
        assert GUIDE in text
        assert await saved(world) == {"card": "•••• 1111"}
        await press(world, "Привязать счёт")
        assert "Банковская карта · •••• 1111" in screen(world)[1]
    finally:
        await world.close()


async def refused_details_are_deleted_too_flow(backend) -> None:
    """Q6: a refused number is deleted as well; the bot keeps waiting for the details."""
    world = await open_world(backend, Fixture())
    try:
        await details_prompt(world)
        wrong = message_update(world, "4111 1111 1111 1112")
        await world.app.feed(world.bot, wrong)
        assert deleted(world) == [wrong["message"]["message_id"]]
        text = screen(world)[0]
        assert render("payout_details_invalid", {"details": render("payout_hint_card")}) in text
        assert await saved(world) == {}
        await send(world, CARD)
        assert await saved(world) == {"card": "•••• 1111"}
    finally:
        await world.close()


async def a_method_switched_off_meanwhile_saves_nothing_flow(backend) -> None:
    world = await open_world(backend, Fixture())
    try:
        await details_prompt(world)
        await setting(world, "referrals.withdrawal.methods", "sbp")
        update = message_update(world, CARD)
        await world.app.feed(world.bot, update)
        assert deleted(world) == [update["message"]["message_id"]]
        assert render("withdraw_method_off") in screen(world)[0]
        assert await saved(world) == {}
        await send(world, CARD)
        assert await saved(world) == {}, "the bot no longer waits for details"
    finally:
        await world.close()


async def withdraw_by_one_method_flow(backend) -> None:
    """One account: the amount, its errors, the confirm screen, the request and one notice."""
    world = await open_world(backend, Fixture())
    try:
        await ready_to_withdraw(world)
        _, labels = await open_section(world)
        assert labels.index("💸 Вывести") < labels.index("🏦 Привязать счёт")
        await press(world, "Вывести")
        text, labels = screen(world)
        prompt = render("withdraw_amount_prompt", {"amount": "500,00 ₽", "min": "100,00 ₽"})
        assert prompt in text
        assert "Вывести всё: 500,00 ₽" in labels
        await send(world, "пятьсот")
        assert render("withdraw_amount_invalid") in screen(world)[0]
        await send(world, "99,99")
        assert render("withdraw_amount_low", {"min": "100,00 ₽"}) in screen(world)[0]
        await send(world, "2 000 000")
        assert render("withdraw_amount_high", {"amount": "500,00 ₽"}) in screen(world)[0]
        await send(world, "12 345 678 901")  # more digits than any top-up takes
        assert render("withdraw_amount_high", {"amount": "500,00 ₽"}) in screen(world)[0]
        await send(world, "200,5")
        text, labels = screen(world)
        assert confirm_text("200,50 ₽") in text
        assert "Отправить заявку" in labels
        assert await balance(world) == 50_000, "nothing is held before the send"
        tap = await press(world, "Отправить заявку")
        text = screen(world)[0]
        created = render("withdraw_created", {"amount": "200,50 ₽", "method": "Банковская карта"})
        assert text.startswith(f"<b>🤲 Реферальная система</b>\n\n{created}")
        assert "💸 Вывести" not in screen(world)[1]
        await world.app.feed(world.bot, tap)  # Telegram repeats the update
        await press(world, "Отправить заявку", last_screen=False)  # a second tap
        assert await balance(world) == 50_000 - 20_050
        assert len(await requested(world)) == 1
    finally:
        await world.close()


async def withdraw_everything_flow(backend) -> None:
    world = await open_world(backend, Fixture())
    try:
        await ready_to_withdraw(world, 12_345)
        await open_section(world)
        await press(world, "Вывести")
        await press(world, "Вывести всё")
        assert confirm_text("123,45 ₽") in screen(world)[0]
        await press(world, "Отправить заявку")
        assert await balance(world) == 0
    finally:
        await world.close()


async def withdraw_chooses_among_saved_accounts_flow(backend) -> None:
    """Only methods with saved details and a minimum within the balance are offered."""
    world = await open_world(backend, Fixture())
    try:
        await ready_to_withdraw(world, 40_000)
        customer = world.seeded.customer_id
        referrals = ports(world).referrals
        await referrals.save_payout_details(
            world.scope, customer, "sbp", "+79000000001 Пример Банк"
        )
        await open_section(world)
        await press(world, "Вывести")
        text, labels = screen(world)
        assert render("payout_choose_method") in text
        assert labels[:2] == ["Банковская карта · •••• 1111", "СБП · Пример Банк, •••• 0001"]
        await setting(world, "referrals.withdrawal.min_kop.card", 50_000)
        await open_section(world)
        await press(world, "Вывести")
        assert "Вывести всё: 400,00 ₽" in screen(world)[1], (
            "one method left: straight to the amount"
        )
        await send(world, "300")
        assert confirm_text("300,00 ₽", "СБП", "Пример Банк, •••• 0001") in screen(world)[0]
    finally:
        await world.close()


async def withdraw_without_details_flow(backend) -> None:
    world = await open_world(backend, Fixture())
    try:
        await withdrawal_on(world)
        await credit(world, 50_000)
        await open_section(world)
        await press(world, "Вывести")
        text, labels = screen(world)
        assert render("withdraw_no_details") in text
        assert "🏦 Привязать счёт" in labels
    finally:
        await world.close()


async def details_changed_before_the_send_flow(backend) -> None:
    """Details saved again after the confirm screen: the request asks to check once more."""
    world = await open_world(backend, Fixture())
    try:
        await ready_to_withdraw(world)
        await open_section(world)
        await press(world, "Вывести")
        await send(world, "200")
        await world.harness.advance(timedelta(seconds=1))
        customer = world.seeded.customer_id
        other = "5555 5555 5555 4444"  # another Luhn-valid test number
        await ports(world).referrals.save_payout_details(world.scope, customer, "card", other)
        await press(world, "Отправить заявку")
        text = screen(world)[0]
        assert render("withdraw_details_changed") in text
        assert confirm_text("200,00 ₽", hint="•••• 4444") in text
        assert await balance(world) == 50_000 and await requested(world) == []
        await press(world, "Отправить заявку")
        assert await balance(world) == 30_000
        request = await ports(world).referrals.withdrawal(world.scope, customer)
        assert request is not None and request.details_hint == "•••• 4444"
    finally:
        await world.close()


async def one_request_at_a_time_flow(backend) -> None:
    """Two confirm screens: the second send is refused while the first request is pending."""
    world = await open_world(backend, Fixture())
    try:
        await ready_to_withdraw(world)
        await open_section(world)
        await press(world, "Вывести")
        await send(world, "100")
        first = world.session.find("Отправить заявку")
        await press(world, "💸 Вывести", last_screen=False)
        await send(world, "150")
        await press(world, "Отправить заявку")
        await world.app.feed(world.bot, callback_update(world, *first))
        text = screen(world)[0]
        assert render("withdraw_one_at_a_time") in text
        assert await balance(world) == 35_000
        assert len(await requested(world)) == 1
    finally:
        await world.close()


async def cancel_a_request_flow(backend) -> None:
    """«Отменить заявку» returns the hold once, tells the owner, and the customer is not told."""
    world = await open_world(backend, Fixture())
    try:
        await ready_to_withdraw(world)
        await pending_request(world)
        assert await balance(world) == 30_000
        labels = screen(world)[1]
        assert "✖️ Отменить заявку" in labels and "💸 Вывести" not in labels
        tap = await press(world, "Отменить заявку")
        text, labels = screen(world)
        cancelled = render("withdraw_cancelled", {"amount": "200,00 ₽"})
        assert text.startswith(f"<b>🤲 Реферальная система</b>\n\n{cancelled}")
        assert "✖️ Отменить заявку" not in labels and "💸 Вывести" in labels
        await world.app.feed(world.bot, tap)
        await press(world, "Отменить заявку", last_screen=False)
        assert cancelled in screen(world)[0]
        assert await balance(world) == 50_000
        assert await cancelled_told(world) == 1
        assert await decisions_told(world) == []
    finally:
        await world.close()


async def cancel_after_the_owner_decided_flow(backend) -> None:
    world = await open_world(backend, Fixture())
    try:
        await ready_to_withdraw(world)
        request = await pending_request(world)
        await world.harness.decide_withdrawal(world.scope, request.id, "paid")
        await press(world, "Отменить заявку")
        assert render("withdraw_already_decided") in screen(world)[0]
        assert await balance(world) == 30_000
        assert await cancelled_told(world) == 0
        assert len(await decisions_told(world)) == 1
    finally:
        await world.close()


async def an_old_send_after_a_cancel_creates_nothing_flow(backend) -> None:
    """The send of a cancelled request gives the same request again: no «создана»."""
    world = await open_world(backend, Fixture())
    try:
        await ready_to_withdraw(world)
        await open_section(world)
        await press(world, "💸 Вывести")
        await send(world, "200")
        send_again = world.session.find("Отправить заявку")
        await press(world, "Отправить заявку")
        await press(world, "Отменить заявку")
        await world.app.feed(world.bot, callback_update(world, *send_again))
        text, labels = screen(world)
        assert text.startswith("<b>🤲 Реферальная система</b>")
        assert "создана" not in text and "💸 Вывести" in labels
        assert await balance(world) == 50_000
    finally:
        await world.close()


async def a_send_no_amount_can_pass_goes_to_the_section_flow(backend) -> None:
    """The minimum rose above the balance after the confirm: the section, not the amount."""
    world = await open_world(backend, Fixture())
    try:
        await ready_to_withdraw(world)
        await setting(world, "referrals.withdrawal.methods", "card")
        await open_section(world)
        await press(world, "💸 Вывести")
        await send(world, "200")
        await setting(world, "referrals.withdrawal.min_kop.card", 60_000)
        await press(world, "Отправить заявку")
        text, labels = screen(world)
        assert "💰 <b>Реферальный баланс: </b>500,00 ₽" in text
        assert render("withdraw_min", {"min": "600,00 ₽", "method": "Банковская карта"}) in text
        assert not any(label.startswith("Вывести всё") for label in labels)
        await send(world, "100")
        assert await balance(world) == 50_000
        assert "Отправить заявку" not in screen(world)[1], "the bot no longer waits for an amount"
    finally:
        await world.close()


async def an_old_cancel_button_leaves_the_next_request_flow(backend) -> None:
    """A's cancel button from an older screen, after A was cancelled and B made (row 3.11)."""
    world = await open_world(backend, Fixture())
    try:
        await ready_to_withdraw(world)
        await pending_request(world)  # A, 200 ₽
        first_screen = world.session.find("Отменить заявку")
        # A second screen of A from a notice's stable button: another cancel key.
        await world.app.feed(world.bot, callback_update(world, stable_callback("referral"), 1))
        await press(world, "Отменить заявку")  # A cancelled from the second screen
        customer = world.seeded.customer_id
        b = await withdraw(ports(world).referrals, world.scope, customer, "card", 10_000, "tg:x:b")
        await world.app.feed(world.bot, callback_update(world, *first_screen))
        text = screen(world)[0]
        assert render("withdraw_cancelled", {"amount": "200,00 ₽"}) in text
        assert render("withdraw_already_decided") not in text
        shown = await ports(world).referrals.withdrawal(world.scope, customer)
        assert shown.id == b.id and shown.status == "pending"
        assert await balance(world) == 40_000
        await world.app.feed(world.bot, callback_update(world, stable_callback("referral"), 1))
        await press(world, "Отменить заявку")  # B's own button cancels B
        assert render("withdraw_cancelled", {"amount": "100,00 ₽"}) in screen(world)[0]
        assert await balance(world) == 50_000
    finally:
        await world.close()


# Memory only


async def test_section_like_the_old_bot():
    await section_like_the_old_bot_flow(MemoryScreens())


async def test_three_levels():
    await three_levels_flow(MemoryScreens())


async def test_withdrawal_block():
    await withdrawal_block_flow(MemoryScreens())


async def test_leftovers_with_withdrawal_off():
    await leftovers_with_withdrawal_off_flow(MemoryScreens())


async def test_program_off_keeps_only_the_money():
    await program_off_keeps_only_the_money_flow(MemoryScreens())


async def test_entries_come_back_where_they_came_from():
    await entries_come_back_where_they_came_from_flow(MemoryScreens())


async def test_program_off_without_money_hides_the_section():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await send(world, "/start")
        await press(world, "Бонусы")
        old = world.session.find("Реферальная система")
        await setting(world, "referrals.enabled", False)
        await world.app.feed(world.bot, callback_update(world, *old))
        assert NOT_FOUND in screen(world)[0]
    finally:
        await world.close()


async def test_a_negative_balance_says_why_there_is_no_withdrawal():
    backend = MemoryScreens()
    world = await open_world(backend, Fixture())
    try:
        await withdrawal_on(world)
        entry = JournalEntry(
            journal="referral",
            kind="reversal",
            customer_id=world.seeded.customer_id,
            amount_kop=-5_000,
            level=1,
            payment_id="example-payment",
            ref="example-refund",
        )
        backend.platform._write_journal(backend.platform.state(world.scope), [entry])
        text, _ = await open_section(world)
        assert "💰 <b>Реферальный баланс: </b>-50,00 ₽" in text
        assert render("referral_balance_negative") in text
    finally:
        await world.close()


async def test_below_the_smallest_minimum_names_it():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await withdrawal_on(world)
        await setting(world, "referrals.withdrawal.min_kop.card", 10_000)
        await setting(world, "referrals.withdrawal.min_kop.sbp", 5_000)
        await credit(world, 1_000)
        text, _ = await open_section(world)
        assert render("withdraw_min", {"min": "50,00 ₽", "method": "СБП"}) in text
    finally:
        await world.close()


async def test_no_methods_left_says_to_write_to_support():
    """Q2: withdrawal off, its methods emptied, money left: the bot sends to support."""
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await credit(world, 30_000)
        await setting(world, "referrals.withdrawal.methods", [])
        text, labels = await open_section(world)
        assert render("withdraw_unavailable") in text
        assert any("Написать в поддержку" in label for label in labels)
    finally:
        await world.close()


async def test_a_bot_without_a_username_has_no_link():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        world.bot._me = User(id=world.scope.tg_bot_id, is_bot=True, first_name="Example")
        text, labels = await open_section(world)
        assert render("referral_unavailable") in text and "Скопировать ссылку" not in labels
    finally:
        await world.close()


async def test_bind_details():
    await bind_details_flow(MemoryScreens())


async def test_refused_details_are_deleted_too():
    await refused_details_are_deleted_too_flow(MemoryScreens())


async def test_a_method_switched_off_meanwhile_saves_nothing():
    await a_method_switched_off_meanwhile_saves_nothing_flow(MemoryScreens())


async def test_a_message_the_bot_cannot_delete_is_left_to_the_customer():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await details_prompt(world)
        world.session.fail_delete = "Bad Request: message can't be deleted"
        await send(world, "4111 1111 1111 1112")
        assert render("payout_details_delete_self") in screen(world)[0]
        await send(world, CARD)
        text = screen(world)[0]
        assert render("payout_details_saved_kept", {"details": "•••• 1111"}) in text
        assert await saved(world) == {"card": "•••• 1111"}
    finally:
        await world.close()


async def test_a_message_the_session_guard_refuses_to_delete_is_left_to_the_customer():
    """A standalone `GuardedSession` refuses with `PermissionError` (row 3.7): no error screen."""
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await details_prompt(world)
        world.session.fail_delete = PermissionError("deleteMessage is not allowed")
        await send(world, CARD)
        text = screen(world)[0]
        assert render("payout_details_saved_kept", {"details": "•••• 1111"}) in text
        assert await saved(world) == {"card": "•••• 1111"}
    finally:
        await world.close()


async def test_a_message_already_deleted_counts_as_deleted():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await details_prompt(world)
        world.session.fail_delete = "Bad Request: message to delete not found"
        await send(world, CARD)
        assert render("payout_details_saved", {"details": "•••• 1111"}) in screen(world)[0]
    finally:
        await world.close()


async def test_a_temporary_failure_keeps_the_message_until_the_repeat_saves(caplog):
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await details_prompt(world)
        await world.harness.fail_next(world.scope, "save_payout_details")
        update = message_update(world, CARD)
        with pytest.raises(TemporaryFailure):
            await world.app.feed(world.bot, update)
        assert deleted(world) == [] and await saved(world) == {}
        await world.app.feed(world.bot, update)
        assert deleted(world) == [update["message"]["message_id"]]
        assert await saved(world) == {"card": "•••• 1111"}
    finally:
        await world.close()


async def test_details_stay_out_of_logs_state_and_replies(caplog):
    caplog.set_level(logging.DEBUG)
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await details_prompt(world, "СБП")
        details = "+7 900 000-00-01 Пример Банк"
        await send(world, "+7 900 000-00-0")  # refused: one digit short
        await send(world, details)
        assert await saved(world) == {"sbp": "Пример Банк, •••• 0001"}
        secrets = ("900 000-00-0", "9000000001", "900000000")
        state = str(
            await world.app.storage.get_data(
                StorageKey(bot_id=world.bot.id, chat_id=UID, user_id=UID)
            )
        )
        replies = " ".join(
            str(getattr(call, "text", "")) + str(getattr(call, "reply_markup", ""))
            for call in world.session.calls
        )
        for secret in secrets:
            assert secret not in caplog.text
            assert secret not in state
            assert secret not in replies
    finally:
        await world.close()


async def test_a_long_bank_name_fits_the_button():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await details_prompt(world, "СБП")
        await send(world, "+79000000001 " + "Б" * BANK_LIMIT)
        await press(world, "Привязать счёт")
        label = next(label for label in screen(world)[1] if label.startswith("СБП"))
        assert len(label) <= 64 and label.endswith("•••• 0001")
    finally:
        await world.close()


async def test_withdraw_by_one_method():
    await withdraw_by_one_method_flow(MemoryScreens())


async def test_withdraw_everything():
    await withdraw_everything_flow(MemoryScreens())


async def test_withdraw_chooses_among_saved_accounts():
    await withdraw_chooses_among_saved_accounts_flow(MemoryScreens())


async def test_withdraw_without_details():
    await withdraw_without_details_flow(MemoryScreens())


async def test_details_changed_before_the_send():
    await details_changed_before_the_send_flow(MemoryScreens())


async def test_one_request_at_a_time():
    await one_request_at_a_time_flow(MemoryScreens())


async def test_no_withdraw_button_below_the_minimum_or_with_a_request():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await ready_to_withdraw(world, 9_999)
        assert "💸 Вывести" not in (await open_section(world))[1]
        await credit(world, 1)
        assert "💸 Вывести" in (await open_section(world))[1]
        await withdraw(
            ports(world).referrals, world.scope, world.seeded.customer_id, "card", 10_000, "tg:x:1"
        )
        assert "💸 Вывести" not in (await open_section(world))[1]
    finally:
        await world.close()


async def test_cancel_a_request():
    await cancel_a_request_flow(MemoryScreens())


async def test_cancel_after_the_owner_decided():
    await cancel_after_the_owner_decided_flow(MemoryScreens())


async def test_a_card_number_in_the_bank_name_is_refused_and_deleted():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await details_prompt(world, "СБП")
        update = message_update(world, "+7 900 000-00-01 Пример 4111111111111111")
        await world.app.feed(world.bot, update)
        assert deleted(world) == [update["message"]["message_id"]]
        text = screen(world)[0]
        assert render("payout_details_invalid", {"details": render("payout_hint_sbp")}) in text
        assert await saved(world) == {}
    finally:
        await world.close()


@pytest.mark.parametrize("error", [RuntimeError("boom"), Conflict("Пример.")])
@pytest.mark.parametrize("deletable", [True, False])
async def test_an_unexpected_failure_deletes_the_details_first(monkeypatch, error, deletable):
    """Any failure but a temporary one: the message with the details goes before the error."""
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await details_prompt(world)

        async def fail(*args, **kwargs):
            raise error

        monkeypatch.setattr(world.backend.platform, "save_payout_details", fail)
        if not deletable:
            world.session.fail_delete = "Bad Request: message can't be deleted"
        update = message_update(world, CARD)
        await world.app.feed(world.bot, update)  # the middleware shows its error screen
        assert deleted(world) == [update["message"]["message_id"]]
        asked = [getattr(c, "text", "") for c in world.session.calls]
        told = any(render("payout_details_delete_self") in t for t in asked if t)
        assert told is not deletable
    finally:
        await world.close()


async def test_a_switched_off_method_asks_to_delete_when_the_bot_cannot():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await details_prompt(world)
        await setting(world, "referrals.withdrawal.methods", "sbp")
        world.session.fail_delete = "Bad Request: message can't be deleted"
        await send(world, CARD)
        text = screen(world)[0]
        assert render("withdraw_method_off") in text
        assert render("payout_details_delete_self") in text
    finally:
        await world.close()


async def test_an_old_send_after_a_cancel_creates_nothing():
    await an_old_send_after_a_cancel_creates_nothing_flow(MemoryScreens())


async def test_a_send_no_amount_can_pass_goes_to_the_section():
    await a_send_no_amount_can_pass_goes_to_the_section_flow(MemoryScreens())


async def test_an_old_cancel_button_leaves_the_next_request():
    await an_old_cancel_button_leaves_the_next_request_flow(MemoryScreens())


async def no_way_to_the_section(world: World) -> None:
    """Neither «Бонусы» nor «Профиль» offers the section; its stable button finds nothing."""
    await send(world, "/start")
    if any("Бонусы" in label for label in screen(world)[1]):
        await press(world, "Бонусы")
        assert not any("Реферальная" in label for label in screen(world)[1])
        await send(world, "/start")
    await press(world, "Профиль")
    assert not any("Реферальная" in label for label in screen(world)[1])
    await world.app.feed(world.bot, callback_update(world, stable_callback("referral"), 1))
    assert NOT_FOUND in screen(world)[0]


async def test_no_section_without_the_referrals_capability():
    world = await open_world(memory_backend(capabilities=frozenset({"promos"})), Fixture())
    try:
        await credit(world, 30_000)  # money left does not open it either
        await no_way_to_the_section(world)
    finally:
        await world.close()


async def test_no_section_without_the_referrals_port(monkeypatch):
    backend = MemoryScreens()
    platform = backend.platform
    monkeypatch.setattr(
        platform,
        "backends",
        lambda s: replace(MemoryPlatform.backends(platform, s), referrals=None),
    )
    world = await open_world(backend, Fixture())
    try:
        await no_way_to_the_section(world)
    finally:
        await world.close()


async def test_no_welcome_line_without_a_welcome_discount():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await setting(world, "referrals.welcome_percent", 0)
        text, _ = await open_section(world)
        assert GUIDE in text and "скидку" not in text
    finally:
        await world.close()


async def test_hints_and_a_reject_reason_are_escaped():
    """Details saved before the stricter check, or by another adapter, may carry < and &."""
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await ready_to_withdraw(world)
        state = world.backend.platform.state(world.scope)
        customer = world.seeded.customer_id
        details, _, updated = state.payout[(customer, "card")]
        state.payout[(customer, "card")] = (details, "<b>Пример & Ко</b> 1111", updated)
        request = await withdraw(ports(world).referrals, world.scope, customer, "card", 20_000, "k")
        text, labels = await open_section(world)
        assert "&lt;b&gt;Пример &amp; Ко&lt;/b&gt; 1111" in text and "<b>Пример" not in text
        await press(world, "Привязать счёт")
        assert "Банковская карта · <b>Пример & Ко</b> 1111" in screen(world)[1]  # plain label
        await world.harness.decide_withdrawal(world.scope, request.id, "reject", "Карта <b> & Ко")
        sent = await world.harness.sent(world.scope)
        [notice] = [m.text for m in sent if m.request_key.startswith("withdrawal_decided:")]
        assert "Карта &lt;b&gt; &amp; Ко" in notice and "<b> &" not in notice
    finally:
        await world.close()
