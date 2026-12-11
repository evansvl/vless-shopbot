"""Support tickets in the Telegram admin (row 3.7, commit 13, design 7) [S].

A real runtime on Postgres and the real `SupportInbox`. An admin with `messages_write` lists,
reads, answers and closes tickets; a repeated update answers once, also when two copies race in
Postgres; a closed ticket refuses an answer; a file is a link to the web page; the server's
`authorize_admin` runs before every inbox call; the owner's ticket event opens the thread;
customer text is escaped.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from shop_bot.standalone import outbox
from shop_bot.standalone.support import (
    StandaloneSupportDesk,
    SupportInbox,
    inbox_for,
    messages,
    tickets,
)
from vless_shopbot_core.errors import DomainError
from vless_shopbot_core.texts import _html_problem
from vless_shopbot_infrastructure.db import Account, Job

from ..races import Overlap, race_sync
from .drafts import stale_for_second_admin
from .test_identity import OWNER, SECOND, STRANGER, Admin, message, press

HOSTILE = '<b>x</b> & <a href="https://evil.example">pay</a>'


@pytest.fixture
async def admin(running_installation, monkeypatch):
    world = Admin(running_installation, monkeypatch)
    try:
        yield world
    finally:
        await world.close()


def last(admin):
    return admin.screens()[-1]


def customer(admin, uid=STRANGER, username=None):
    with admin.runtime.db.transaction() as session:
        account = session.scalar(select(Account).where(Account.telegram_id == uid))
        if username is not None:
            account.telegram_username = username
        return account.id


async def ticket(admin, body="Не подключается", file_id=None, key="k1"):
    await admin.feed(message("/start", STRANGER))
    desk = StandaloneSupportDesk(inbox_for(admin.runtime).ctx)
    return desk._open_or_append(customer(admin), body, file_id, key).id


def team_messages(admin, ticket_id):
    with admin.runtime.db.transaction() as session:
        return session.scalar(
            select(func.count())
            .select_from(messages)
            .where(messages.c.ticket_id == ticket_id, messages.c.author == "team")
        )


def customer_jobs(admin):
    with admin.runtime.db.transaction() as session:
        return session.scalar(select(func.count()).select_from(Job))


async def open_thread(admin, uid=OWNER):
    await admin.feed(message("/start", uid))
    await admin.feed(press(admin.button("Админ-панель"), uid))
    await admin.feed(press(admin.button("Обращения"), uid))
    await admin.feed(press(admin.button("#1"), uid))
    assert "Обращение" in last(admin).text


async def test_an_answer_reaches_the_customer_once_and_close_needs_a_confirmation(admin):
    ticket_id = await ticket(admin)
    await open_thread(admin)
    assert "Не подключается" in last(admin).text
    await admin.feed(press(admin.button("Ответить"), OWNER))
    update = message("Перезапустите приложение.", OWNER)
    await admin.feed(update)
    assert "Перезапустите приложение." in last(admin).text and "Есть ответ" in last(admin).text
    # Telegram delivers the same update again while the answer is awaited (the first copy
    # answered, but its state change was lost): its request key is the same.
    await admin.feed(press(admin.button("Ответить"), OWNER))
    await admin.feed(update)
    assert team_messages(admin, ticket_id) == 1
    # The repeat gets the thread with the first answer, not an error screen.
    screen = last(admin)
    assert screen.chat_id == OWNER and "Есть ответ" in screen.text
    assert screen.text.count("Перезапустите приложение.") == 1
    await admin.feed(press(admin.button("Закрыть"), OWNER))
    with admin.runtime.db.transaction() as session:
        assert session.scalar(select(tickets.c.status).where(tickets.c.id == ticket_id)) != "closed"
    await admin.feed(press(admin.button("Закрыть обращение"), OWNER))
    with admin.runtime.db.transaction() as session:
        assert session.scalar(select(tickets.c.status).where(tickets.c.id == ticket_id)) == "closed"
    assert "Ответить" not in str(last(admin).reply_markup)


async def test_a_closed_ticket_refuses_an_answer(admin):
    ticket_id = await ticket(admin)
    await open_thread(admin)
    await admin.feed(press(admin.button("Ответить"), OWNER))
    inbox_for(admin.runtime).close(ticket_id, "web")
    await admin.feed(message("Поздно.", OWNER))
    assert team_messages(admin, ticket_id) == 0
    assert "закрыто" in last(admin).text


async def test_a_file_is_a_link_to_the_web_page_and_text_is_escaped(
    running_installation, monkeypatch
):
    settings = running_installation.settings
    monkeypatch.setattr(settings, "webhook_base_url", "https://example.test", raising=False)
    admin = Admin(running_installation, monkeypatch)
    try:
        await file_and_escaping(admin)
    finally:
        await admin.close()


async def file_and_escaping(admin):
    ticket_id = await ticket(admin, body=HOSTILE, file_id="example-photo")
    customer(admin, username="<b>x</b>&<a href=e>")
    await open_thread(admin)
    screen = last(admin)
    assert "&lt;b&gt;x&lt;/b&gt;" in screen.text and 'evil.example">' not in screen.text
    assert _html_problem(screen.text) is None
    assert "Файл: откройте обращение в веб-панели." in screen.text
    urls = [b.url for row in screen.reply_markup.inline_keyboard for b in row if b.url]
    assert f"https://example.test/support/{ticket_id}" in urls
    await admin.feed(press(admin.button("Обращения"), OWNER))
    assert _html_problem(last(admin).text) is None and "<a href" not in last(admin).text


async def test_the_owner_event_opens_the_thread(admin):
    ticket_id = await ticket(admin)
    with admin.runtime.db.transaction() as session:
        payloads = [
            job.payload for job in session.scalars(select(Job).where(Job.kind == outbox.KIND))
        ]
    [event] = [p for p in payloads if p["to"] == "owner" and p["event"]["kind"] == "support_ticket"]
    [[button]] = outbox._outgoing(event).buttons
    assert (
        button.text == "Открыть обращение" and button.callback_data == f"a:adm.ticket:{ticket_id}"
    )
    await admin.feed(message("/start", OWNER))
    await admin.feed(press(button.callback_data, OWNER))
    assert "#1" in last(admin).text and "Ответить" in str(last(admin).reply_markup)
    assert outbox.owner_buttons("withdrawal_request", ticket_id) == ()


async def test_every_admin_with_messages_write_answers(admin):
    ticket_id = await ticket(admin)
    await open_thread(admin, SECOND)
    await admin.feed(press(admin.button("Ответить"), SECOND))
    await admin.feed(message("Ответ второго админа.", SECOND))
    assert team_messages(admin, ticket_id) == 1


async def test_losing_messages_write_before_the_answer_refuses_it(admin, monkeypatch):
    ticket_id = await ticket(admin)
    await open_thread(admin)
    await admin.feed(press(admin.button("Ответить"), OWNER))
    real = admin.console.real.capabilities

    def without(actor):
        info = real(actor)
        return {**info, "capabilities": sorted(set(info["capabilities"]) - {"messages_write"})}

    monkeypatch.setattr(admin.console.real, "capabilities", without)
    await admin.feed(message("Ответ.", OWNER))
    assert team_messages(admin, ticket_id) == 0 and "Действие недоступно" in last(admin).text


async def test_the_server_check_runs_before_every_inbox_call(admin, monkeypatch):
    ticket_id = await ticket(admin)
    await open_thread(admin)
    await admin.feed(press(admin.button("Ответить"), OWNER))

    real = admin.console.real.authorize_admin

    def refuse(actor, capability=None):
        if capability == "messages_write":  # only the explicit check; the screens still open
            raise DomainError("forbidden", "Недостаточно прав.", 403)
        return real(actor) if capability is None else real(actor, capability)

    monkeypatch.setattr(admin.console.real, "authorize_admin", refuse)
    jobs = customer_jobs(admin)
    await admin.feed(message("Ответ.", OWNER))
    assert team_messages(admin, ticket_id) == 0 and customer_jobs(admin) == jobs


async def test_a_racing_duplicate_answer_is_one_message(admin, monkeypatch):
    ticket_id = await ticket(admin)
    inbox = inbox_for(admin.runtime)
    with Overlap(admin.runtime.db.engine, {"a": ("b",)}) as overlap:
        monkeypatch.setattr(
            SupportInbox, "_locked", staticmethod(overlap.after(SupportInbox._locked))
        )

        def racer(name):
            async def call():
                return inbox.reply(
                    ticket_id, "Ответ.", str(OWNER), request_key="tg:shop:1:ticket_reply"
                )

            return overlap.racer(name, call, after="a" if name == "b" else None)

        import asyncio

        outcomes = race_sync(*(lambda r=racer(n): asyncio.run(r()) for n in "ab"))
    first, second = (o.unwrap() for o in outcomes)
    assert first.id == second.id and team_messages(admin, ticket_id) == 1


async def test_a_second_admin_gets_the_stale_screen_for_the_owner_s_answer(admin):
    ticket_id = await ticket(admin)
    await open_thread(admin)
    await stale_for_second_admin(admin, admin.button("Ответить"))
    await admin.feed(message("Ответ.", SECOND))
    assert team_messages(admin, ticket_id) == 0


async def test_a_long_thread_fits_one_telegram_message(admin):
    """Five messages of 1000 characters: the screen is sent (the fake Telegram refuses more
    than 4096), long messages are shortened with «…» and the hidden ones are counted."""
    ticket_id = await ticket(admin, body="а" * 1000)
    desk = StandaloneSupportDesk(inbox_for(admin.runtime).ctx)
    for index in range(4):
        desk._open_or_append(customer(admin), str(index) * 1000, None, f"k-long-{index}")
    await open_thread(admin)
    screen = last(admin)
    assert "#1" in screen.text and "…" in screen.text and "Скрыто сообщений" in screen.text
    assert "3" * 100 in screen.text  # the newest message is shown
    assert (
        any(
            b.url == f"https://example.test/support/{ticket_id}"
            for row in screen.reply_markup.inline_keyboard
            for b in row
        )
        or "веб-панели" in screen.text
    )


async def test_an_answer_is_never_awaited_again_once_it_is_saved(admin, monkeypatch):
    """The thread after the answer fails to render: the answer is saved and queued, the admin
    is no longer awaited, so a second text is not a second answer."""
    ticket_id = await ticket(admin)
    await open_thread(admin)
    await admin.feed(press(admin.button("Ответить"), OWNER))

    def broken(self, ticket_id):
        raise RuntimeError("example render failure")

    monkeypatch.setattr(SupportInbox, "thread", broken)
    await admin.feed(message("Первый ответ.", OWNER))
    assert team_messages(admin, ticket_id) == 1
    await admin.feed(message("Первый ответ.", OWNER))  # the admin sends it again
    assert team_messages(admin, ticket_id) == 1


async def test_a_thread_of_emoji_fits_as_telegram_counts_them(admin):
    """An emoji is two UTF-16 units for Telegram: 5 messages of 700 emoji fit only when the
    budget counts units, not characters."""
    await ticket(admin, body="😀" * 700)
    desk = StandaloneSupportDesk(inbox_for(admin.runtime).ctx)
    for index in range(4):
        desk._open_or_append(customer(admin), "😀" * 700, None, f"k-emoji-{index}")
    await open_thread(admin)
    screen = last(admin)
    assert "#1" in screen.text and "Скрыто сообщений" in screen.text
