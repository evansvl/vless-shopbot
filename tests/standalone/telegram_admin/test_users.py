"""Users in the Telegram admin (row 3.7, commit 9): search, card, invitees, a message [S].

A real runtime on Postgres. Every value of a user is escaped; the awaited text is behind
`IsAdmin`; the reviewed draft is the data of its «Сохранить» button, so a second press repeats
the same idempotency key.
"""

from __future__ import annotations

import pytest
from aiogram.methods import EditMessageText, SendMessage
from sqlalchemy import select

from vless_shopbot_core.texts import _html_problem
from vless_shopbot_infrastructure.db import Account

from .drafts import refused_after_losing, stale_for_second_admin
from .test_identity import OWNER, SECOND, STRANGER, Admin, message, press

HOSTILE = '<b>x</b> & <a href="https://evil.example">pay</a>'
SHORT = "<b>x</b>&<a href=e>"
"""A hostile Telegram username within the 32 characters of the column."""


@pytest.fixture
async def admin(running_installation, monkeypatch):
    world = Admin(running_installation, monkeypatch)
    try:
        yield world
    finally:
        await world.close()


def last(admin):
    return admin.screens()[-1]


def clean(screen):
    assert "<a" not in screen.text and "<b>x" not in screen.text
    assert _html_problem(screen.text) is None


async def customer(admin, username=SHORT):
    """A customer of the bot with a hostile username and email; its internal id."""
    await admin.feed(message("/start", STRANGER))
    with admin.runtime.db.transaction() as session:
        account = session.scalar(select(Account).where(Account.telegram_id == STRANGER))
        account.telegram_username = username
        account.email = HOSTILE
        return str(account.id)


async def search(admin, text, uid=OWNER):
    await admin.feed(message("/start", uid))
    await admin.feed(press(admin.button("Админ-панель"), uid))
    await admin.feed(press(admin.button("Пользователи"), uid))
    assert "Введите внутренний ID" in last(admin).text
    await admin.feed(message(text, uid))
    return last(admin)


async def test_search_and_card_show_a_hostile_user_literally(admin):
    target = await customer(admin)
    screen = await search(admin, str(STRANGER))
    assert "Найдено: 1" in screen.text
    clean(screen)
    await admin.feed(press(admin.button("@<b>x"), OWNER))
    screen = last(admin)
    assert screen.text.startswith("<b>🪪 Карточка пользователя</b>")
    assert f"Внутренний ID: {target}" in screen.text
    assert "Telegram: @&lt;b&gt;x&lt;/b&gt;" in screen.text
    assert "Email: &lt;b&gt;x" in screen.text
    clean(screen)
    await admin.feed(press(admin.button("Подписки"), OWNER))
    screen = last(admin)
    assert "Подписки\nНет записей" in screen.text
    clean(screen)


async def test_a_hostile_search_query_is_escaped(admin):
    screen = await search(admin, HOSTILE)
    assert "Найдено: 0" in screen.text and "Запрос: &lt;b&gt;x" in screen.text
    clean(screen)


async def test_a_message_keeps_its_formatting_and_a_second_save_repeats_the_key(admin, monkeypatch):
    target = await customer(admin, "example_user")
    await search(admin, str(STRANGER))
    await admin.feed(press(admin.button("@example_user"), OWNER))
    await admin.feed(press(admin.button("Сообщение пользователю"), OWNER))
    sent = message("Привет <b>друг</b>", OWNER)
    sent["message"]["entities"] = [{"type": "bold", "offset": 0, "length": 6}]
    await admin.feed(sent)
    screen = last(admin)
    assert "<b>Привет</b> &lt;b&gt;друг&lt;/b&gt;" in screen.text
    assert _html_problem(screen.text) is None
    saved = []
    real = admin.console.real.bot_message

    def bot_message(actor, target, nodes, key, reason, confirmed=False):
        saved.append((target, key, reason, confirmed))
        return real(actor, target, nodes, key, reason, confirmed=confirmed)

    monkeypatch.setattr(admin.console.real, "bot_message", bot_message)
    token = admin.button("Сохранить")
    before = admin.rows()
    await admin.feed(press(token, OWNER))
    assert "Сообщение сохранено" in last(admin).text
    after = admin.rows()
    await admin.feed(press(token, OWNER))
    assert admin.rows() == after != before
    assert saved[0] == saved[1] and saved[0][0] == target and saved[0][3] is True
    assert saved[0][1].startswith("bot-message:")


async def test_a_removed_admin_typing_into_a_draft_reaches_no_console(admin):
    from shop_bot.db.settings import update_setting

    await admin.feed(message("/start", OWNER))
    await admin.feed(press(admin.button("Админ-панель"), OWNER))
    await admin.feed(press(admin.button("Пользователи"), OWNER))
    update_setting("admin_telegram_id", "102")
    admin.console.calls.clear()
    before = admin.rows()
    await admin.feed(message(str(STRANGER), OWNER))
    edited = message("правка", OWNER)
    await admin.feed(
        {"update_id": edited["update_id"], "edited_message": {**edited["message"], "edit_date": 1}}
    )
    assert admin.console.calls == [] and admin.rows() == before


async def test_a_command_during_a_draft_belongs_to_the_core(admin):
    await admin.feed(message("/start", OWNER))
    await admin.feed(press(admin.button("Админ-панель"), OWNER))
    await admin.feed(press(admin.button("Пользователи"), OWNER))
    admin.console.calls.clear()
    await admin.feed(message("/start", OWNER))
    assert "bot_users_search" not in admin.console.calls
    assert any(
        "Админ-панель" in b.text for row in last(admin).reply_markup.inline_keyboard for b in row
    )


async def test_without_messages_write_there_is_no_message_button(admin, monkeypatch):
    await customer(admin, "example_user")
    real = admin.console.real.capabilities

    def without(actor):
        info = real(actor)
        return {**info, "capabilities": sorted(set(info["capabilities"]) - {"messages_write"})}

    monkeypatch.setattr(admin.console.real, "capabilities", without)
    await search(admin, str(STRANGER))
    await admin.feed(press(admin.button("@example_user"), OWNER))
    labels = [b.text for row in last(admin).reply_markup.inline_keyboard for b in row]
    assert not any("Сообщение" in label for label in labels)
    assert isinstance(last(admin), (EditMessageText, SendMessage))


def test_every_card_section_row_is_escaped():
    from shop_bot.standalone.telegram_admin.render import card
    from shop_bot.standalone.telegram_admin.users import card_lines

    result = {
        "account": {"id": 5, "telegram_username": HOSTILE, "email": HOSTILE},
        "inviter": {"email": HOSTILE},
        "identities": {"aliases": [HOSTILE]},
        "moderation": {"month": HOSTILE},
        "devices": {"items": [{"id": 1, "name": HOSTILE}], "total": 1},
    }
    for selected in (None, "devices"):
        text = card("users_heading", "Карточка пользователя", card_lines(result, selected))
        assert "<a" not in text and "<b>x" not in text and _html_problem(text) is None
    assert "Название: &lt;b&gt;x" in card("users_heading", "К", card_lines(result, "devices"))


async def to_message_review(admin, text="Привет", uid=OWNER):
    await search(admin, str(STRANGER), uid)
    await admin.feed(press(admin.button("@example_user"), uid))
    await admin.feed(press(admin.button("Сообщение пользователю"), uid))
    await admin.feed(message(text, uid))
    assert "Проверьте изменение" in last(admin).text


async def test_losing_messages_write_before_save_refuses_the_message(admin, monkeypatch):
    await customer(admin, "example_user")
    await to_message_review(admin)
    token = admin.button("Сохранить")
    await refused_after_losing(admin, monkeypatch, "messages_write", token, "bot_message")


async def test_a_second_admin_gets_the_stale_screen_for_the_owner_s_message(admin):
    await customer(admin, "example_user")
    await to_message_review(admin)
    await stale_for_second_admin(admin, admin.button("Сохранить"), "bot_message")


async def test_two_admins_writing_at_once_keep_their_own_recipients(admin):
    """The awaited message's recipient is in each admin's own conversation."""
    await customer(admin, "example_user")
    await admin.feed(message("/start", 777_002))
    for uid in (OWNER, SECOND):
        await search(admin, str(STRANGER if uid == OWNER else 777_002), uid)
        await admin.feed(press(admin.button("@example_user" if uid == OWNER else "777002"), uid))
        await admin.feed(press(admin.button("Сообщение пользователю"), uid))
    with admin.runtime.db.transaction() as session:
        first, second = (
            str(session.scalar(select(Account.id).where(Account.telegram_id == uid)))
            for uid in (STRANGER, 777_002)
        )
    await admin.feed(message("Владельцу", OWNER))
    assert last(admin).chat_id == OWNER and f"Аккаунт получателя: {first}" in last(admin).text
    await admin.feed(message("Второму", SECOND))
    assert last(admin).chat_id == SECOND and f"Аккаунт получателя: {second}" in last(admin).text
