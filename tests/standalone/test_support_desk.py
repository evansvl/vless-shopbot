"""Standalone support tickets on Postgres (row 3.6a, spec 8.7): storage, races, the owner's inbox.

The contracts of `SupportDesk` run in test_contracts_standalone.py; here is what only the
standalone storage shows: the rows, owner notifications at most once per 5 minutes, two
messages at once, the answer through the outbox with its delivery mark, closing, the 7-day
auto-close and the attachment download.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select

from shop_bot.standalone import StandaloneContext, outbox, support
from shop_bot.standalone.support import SupportInbox, messages, tickets
from vless_shopbot_core.errors import Conflict, InvalidInput, LimitReached, NotFound
from vless_shopbot_core.models import ShopScope
from vless_shopbot_infrastructure.db import Account, Audit, Database, Job, Setting

from .harness import ManualClock
from .races import race
from .test_outbox_delivery import TOKEN, FakeBot, install

SCOPE = ShopScope(
    shop_id="example-instance", bot_id="shop", bot_code="std001", tg_bot_id=7_100_000_001
)
OWNER = "owner"


@pytest.fixture
def shop(standalone_database):
    db = Database(standalone_database)
    env = {"TELEGRAM_BOT_TOKEN": TOKEN}
    ctx = StandaloneContext(db=db, scope=SCOPE, clock=ManualClock(), env=env, bot=FakeBot())
    install(ctx)
    yield ctx, support.make(ctx), SupportInbox(ctx)
    db.engine.dispose()


def customer(ctx, telegram_id=900_001, username="example_user") -> str:
    with ctx.db.transaction() as session:
        account = Account(telegram_id=telegram_id, telegram_username=username)
        session.add(account)
        session.flush()
        return str(account.id)


def outbox_rows(ctx, to=None):
    with ctx.db.transaction() as session:
        rows = session.scalars(
            select(Job).where(Job.kind == outbox.KIND).order_by(outbox.ACCEPTED)
        ).all()
    return [row for row in rows if to is None or row.payload["to"] == to]


def count(ctx, table, **where) -> int:
    with ctx.db.transaction() as session:
        query = select(func.count()).select_from(table)
        for name, value in where.items():
            query = query.where(table.c[name] == value)
        return session.scalar(query)


async def test_messages_are_stored_with_files_and_the_owner_is_told_every_5_minutes(shop):
    ctx, desk, inbox = shop
    c = customer(ctx)
    first = await desk.open_or_append(SCOPE, c, "Не подключается", None, "k1")
    await desk.open_or_append(SCOPE, c, None, "example-photo", "k2")
    await desk.open_or_append(SCOPE, c, "  ", "example-file", "k3")
    owner = outbox_rows(ctx, "owner")
    assert [row.payload["event"]["kind"] for row in owner] == ["support_ticket"]
    details = dict(owner[0].payload["event"]["details"])
    assert details == {
        "Обращение": "#1",
        "Пользователь": "@example_user (900001)",
        "Сообщение": "Не подключается",
    }
    ctx.clock.advance(timedelta(minutes=5))
    await desk.open_or_append(SCOPE, c, "Есть новости?", None, "k4")
    kinds = [row.payload["event"]["kind"] for row in outbox_rows(ctx, "owner")]
    assert kinds == ["support_ticket", "support_message"]
    view, thread = inbox.thread(first.id)
    assert (view.seq, view.status, view.customer_label) == (1, "open", "@example_user")
    assert [(m.author, m.body, m.has_file) for m in thread] == [
        ("user", "Не подключается", False),
        ("user", None, True),
        ("user", None, True),
        ("user", "Есть новости?", False),
    ]
    assert inbox.file_id(first.id, thread[1].id) == "example-photo"
    with pytest.raises(NotFound):
        inbox.file_id(first.id, thread[0].id)


async def test_two_first_messages_at_once_make_one_ticket(shop):
    ctx, desk, _ = shop
    c = customer(ctx)
    outcomes = await race(
        lambda: desk.open_or_append(SCOPE, c, "Первое", None, "race-1"),
        lambda: desk.open_or_append(SCOPE, c, "Второе", None, "race-2"),
    )
    results = [o.unwrap() for o in outcomes]
    assert len({t.id for t in results}) == 1
    assert sorted(t.just_opened for t in results) == [False, True]
    assert count(ctx, tickets) == 1 and count(ctx, messages) == 2
    assert len(outbox_rows(ctx, "owner")) == 1


async def test_two_customers_at_once_get_different_numbers(shop):
    ctx, desk, _ = shop
    first, second = customer(ctx), customer(ctx, 900_002, "other")
    outcomes = await race(
        lambda: desk.open_or_append(SCOPE, first, "Вопрос", None, "race-a"),
        lambda: desk.open_or_append(SCOPE, second, "Вопрос", None, "race-b"),
    )
    assert sorted(o.unwrap().seq for o in outcomes) == [1, 2]


async def test_the_same_update_twice_at_once_is_one_message(shop):
    ctx, desk, _ = shop
    c = customer(ctx)
    outcomes = await race(
        lambda: desk.open_or_append(SCOPE, c, "Вопрос", None, "same"),
        lambda: desk.open_or_append(SCOPE, c, "Вопрос", None, "same"),
    )
    results = [o.unwrap() for o in outcomes]
    assert [t.just_opened for t in results] == [True, True]
    assert count(ctx, messages) == 1 and len(outbox_rows(ctx, "owner")) == 1


async def test_limits_name_when_to_come_back(shop):
    ctx, desk, _ = shop
    c = customer(ctx)
    start = ctx.clock.now()
    for number in range(10):
        await desk.open_or_append(SCOPE, c, f"Сообщение {number}", None, f"m{number}")
        ctx.clock.advance(timedelta(minutes=1))
    with pytest.raises(LimitReached) as caught:
        await desk.open_or_append(SCOPE, c, "Ещё", None, "m-limit")
    assert caught.value.code == "support_messages_limit"
    assert caught.value.retry_at == start + timedelta(hours=1)
    assert count(ctx, messages) == 10


async def test_answer_goes_through_the_outbox_and_is_marked_delivered(shop):
    ctx, desk, inbox = shop
    c = customer(ctx)
    ticket = await desk.open_or_append(SCOPE, c, "Не подключается", None, "k1")
    inbox.reply(ticket.id, "Обновите <подписку>.", OWNER)
    assert [t.status for t in await desk.tickets(SCOPE, c)] == ["answered"]
    [answer] = outbox_rows(ctx, "customer")
    assert answer.payload["text"] == (
        "<b>💬 Поддержка</b>\n\nОтвет по обращению #1:\n\nОбновите &lt;подписку&gt;."
    )
    assert answer.payload["buttons"][0][0]["callback_data"] == "a:support"
    assert await outbox.make(ctx).deliver_due() == 2  # the owner's notice and the answer
    _, thread = inbox.thread(ticket.id)
    assert thread[-1].author == "team" and thread[-1].delivered_at == ctx.clock.now()
    assert thread[-1].delivery_error is None
    with ctx.db.transaction() as session:
        assert session.scalar(select(Audit.action).where(Audit.target == ticket.id)) == (
            "support_ticket_answered"
        )


async def test_answer_to_a_customer_who_blocked_the_bot_is_marked(shop):
    ctx, desk, inbox = shop
    c = customer(ctx)
    ticket = await desk.open_or_append(SCOPE, c, "Вопрос", None, "k1")
    inbox.reply(ticket.id, "Ответ", OWNER)
    from aiogram.exceptions import TelegramForbiddenError

    from .test_outbox_delivery import METHOD

    sender = outbox.make(ctx)
    assert await sender.deliver_due(limit=1) == 1  # the owner's notice goes first
    ctx.bot.errors.append(TelegramForbiddenError(METHOD, "Forbidden: bot was blocked by the user"))
    assert await sender.deliver_due() == 0
    _, thread = inbox.thread(ticket.id)
    marks = [(m.delivered_at is None, m.delivery_error) for m in thread if m.author == "team"]
    assert marks == [(True, "telegram_blocked")]


async def test_answer_is_refused_on_a_closed_ticket_and_while_the_bot_is_paused(shop):
    ctx, desk, inbox = shop
    c = customer(ctx)
    ticket = await desk.open_or_append(SCOPE, c, "Вопрос", None, "k1")
    with ctx.db.transaction() as session:
        session.add(Setting(key=outbox.PAUSE_KEY, value={"token": "x"}))
    with pytest.raises(Conflict) as caught:
        inbox.reply(ticket.id, "Ответ", OWNER)
    assert caught.value.code == "bot_not_working" and caught.value.status == 409
    with ctx.db.transaction() as session:
        session.delete(session.get(Setting, outbox.PAUSE_KEY))
    assert inbox.close(ticket.id, OWNER) is True
    assert inbox.close(ticket.id, OWNER) is False
    with pytest.raises(Conflict) as caught:
        inbox.reply(ticket.id, "Ответ", OWNER)
    assert caught.value.code == "ticket_closed"
    with pytest.raises(InvalidInput):
        inbox.reply(ticket.id, "   ", OWNER)
    with pytest.raises(NotFound):
        inbox.reply("not-a-ticket", "Ответ", OWNER)
    assert count(ctx, messages, author="team") == 0
    closed = outbox_rows(ctx, "customer")
    assert [row.payload["text"] for row in closed] == [
        "<b>💬 Поддержка</b>\n\nОбращение #1 закрыто. Если вопрос остался, напишите снова."
    ]


async def test_answered_ticket_closes_itself_7_days_after_a_delivered_answer(shop):
    ctx, desk, inbox = shop
    c, other = customer(ctx), customer(ctx, 900_002, "other")
    delivered = await desk.open_or_append(SCOPE, c, "Вопрос", None, "k1")
    pending = await desk.open_or_append(SCOPE, other, "Вопрос", None, "k2")
    inbox.reply(delivered.id, "Ответ", OWNER)
    await outbox.make(ctx).deliver_due()
    inbox.reply(pending.id, "Ответ", OWNER)  # not delivered yet
    ctx.clock.advance(timedelta(days=6, hours=23))
    assert {t.status for t in inbox.list()} == {"answered"}
    ctx.clock.advance(timedelta(hours=2))
    statuses = {t.seq: t.status for t in inbox.list()}
    assert statuses == {delivered.seq: "closed", pending.seq: "answered"}
    view, _ = inbox.thread(delivered.id)
    assert view.closed_at is not None
    again = await desk.open_or_append(SCOPE, c, "Снова не работает", None, "k3")
    assert again.just_opened and again.seq == 3
    assert inbox.counts() == {"open": 1, "answered": 1, "closed": 1}
    assert [t.seq for t in inbox.list("answered")] == [pending.seq]


async def test_a_customer_message_reopens_and_auto_close_skips_it(shop):
    ctx, desk, inbox = shop
    c = customer(ctx)
    ticket = await desk.open_or_append(SCOPE, c, "Вопрос", None, "k1")
    inbox.reply(ticket.id, "Ответ", OWNER)
    await outbox.make(ctx).deliver_due()
    ctx.clock.advance(timedelta(days=3))
    reopened = await desk.open_or_append(SCOPE, c, "Не помогло", None, "k2")
    assert reopened.id == ticket.id and reopened.status == "open"
    ctx.clock.advance(timedelta(days=10))
    assert [t.status for t in inbox.list()] == ["open"]


def test_attachment_is_fetched_through_the_bot_api(standalone_database):
    seen = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/getFile"):
            assert request.url.params["file_id"] == "example-photo"
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "photos/a.jpg"}})
        return httpx.Response(200, content=b"example-bytes")

    content, name = support.fetch_file("123:example", "example-photo", httpx.MockTransport(handle))
    assert (content, name) == (b"example-bytes", "a.jpg")
    assert seen == ["/bot123:example/getFile", "/file/bot123:example/photos/a.jpg"]

    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"ok": False, "description": "Bad Request"})

    with pytest.raises(Conflict) as caught:
        support.fetch_file("123:example", "gone", httpx.MockTransport(refuse))
    assert caught.value.code == "file_unavailable"


async def test_an_answer_to_an_already_blocked_customer_is_marked_at_claim(shop):
    ctx, desk, inbox = shop
    c = customer(ctx)
    ticket = await desk.open_or_append(SCOPE, c, "Вопрос", None, "k1")
    with ctx.db.transaction() as session:
        session.get(Account, int(c)).telegram_notifications_blocked = True
    inbox.reply(ticket.id, "Ответ", OWNER)
    await outbox.make(ctx).deliver_due()
    _, thread = inbox.thread(ticket.id)
    assert [(m.delivered_at, m.delivery_error) for m in thread if m.author == "team"] == [
        (None, "telegram_blocked")
    ]


async def test_auto_close_counts_from_the_delivery_not_the_answer(shop):
    ctx, desk, inbox = shop
    c = customer(ctx)
    ticket = await desk.open_or_append(SCOPE, c, "Вопрос", None, "k1")
    sender = outbox.make(ctx)
    await sender.deliver_due()  # the owner's notice
    inbox.reply(ticket.id, "Ответ", OWNER)
    ctx.clock.advance(timedelta(days=3))
    await sender.deliver_due()  # delivered three days late
    ctx.clock.advance(timedelta(days=5))
    assert [t.status for t in inbox.list()] == ["answered"], (
        "8 days after the answer, 5 after delivery"
    )
    ctx.clock.advance(timedelta(days=2, minutes=1))
    [closed] = inbox.list()
    assert closed.status == "closed"
    assert closed.closed_at == ctx.clock.now() - timedelta(minutes=1)


async def test_an_answer_is_refused_without_a_bot_token(shop):
    ctx, desk, inbox = shop
    c = customer(ctx)
    ticket = await desk.open_or_append(SCOPE, c, "Вопрос", None, "k1")
    ctx.env = {}
    with pytest.raises(Conflict) as caught:
        inbox.reply(ticket.id, "Ответ", OWNER)
    assert caught.value.code == "bot_not_working"
    assert count(ctx, messages, author="team") == 0


def merge(ctx, survivor: str, absorbed: str) -> None:
    """The Telegram account `absorbed` is linked into the cabinet account `survivor`."""
    import fakeredis

    from vless_shopbot_infrastructure.accounts import Accounts
    from vless_shopbot_infrastructure.db import MergeProof
    from vless_shopbot_infrastructure.security import digest

    with ctx.db.transaction() as session:
        session.add(
            MergeProof(
                id="proof",
                source_id=int(survivor),
                target_id=int(absorbed),
                secret_hash=digest("test-secret"),
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
    accounts = Accounts(ctx.db, SimpleNamespace(redis=fakeredis.FakeRedis()), SimpleNamespace())
    accounts.confirm_telegram_link(int(absorbed), "proof.test-secret")


def email_account(ctx) -> str:
    with ctx.db.transaction() as session:
        account = Account(email="example-merge@example.test")
        session.add(account)
        session.flush()
        return str(account.id)


async def test_an_account_merge_joins_two_open_tickets_into_the_older(shop):
    ctx, desk, inbox = shop
    survivor, absorbed = email_account(ctx), customer(ctx)
    older = await desk.open_or_append(SCOPE, survivor, "Вопрос из кабинета", None, "k1")
    ctx.clock.advance(timedelta(minutes=1))
    inbox.reply(older.id, "Ответ", OWNER)
    ctx.clock.advance(timedelta(minutes=1))
    newer = await desk.open_or_append(SCOPE, absorbed, "Вопрос из бота", "example-photo", "k2")
    await asyncio.to_thread(merge, ctx, survivor, absorbed)
    with ctx.db.transaction() as session:
        assert session.get(Account, int(absorbed)) is None
    kept = await desk.tickets(SCOPE, survivor)
    assert [(t.id, t.status) for t in kept] == [(newer.id, "closed"), (older.id, "open")]
    _, thread = inbox.thread(older.id)
    assert [(m.author, m.body) for m in thread] == [
        ("user", "Вопрос из кабинета"),
        ("team", "Ответ"),
        ("user", "Вопрос из бота"),
    ]
    assert inbox.thread(newer.id)[1] == []
    # The merged customer keeps writing into the one ticket in work.
    again = await desk.open_or_append(SCOPE, survivor, "Ещё", None, "k3")
    assert again.id == older.id and not again.just_opened


async def test_an_account_merge_moves_the_tickets_of_the_absorbed_account(shop):
    ctx, desk, inbox = shop
    survivor, absorbed = email_account(ctx), customer(ctx)
    first = await desk.open_or_append(SCOPE, absorbed, "Первый", None, "k1")
    inbox.close(first.id, OWNER)
    second = await desk.open_or_append(SCOPE, absorbed, "Второй", None, "k2")
    await asyncio.to_thread(merge, ctx, survivor, absorbed)
    moved = await desk.tickets(SCOPE, survivor)
    assert [(t.id, t.status) for t in moved] == [(second.id, "open"), (first.id, "closed")]
