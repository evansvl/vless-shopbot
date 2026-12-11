"""Standalone `Outbox` on Postgres: queueing once per key and delivery through the bot (row 2.4)."""

from datetime import timedelta

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.methods import SendMessage
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import select

from shop_bot.standalone import StandaloneContext, jobs, outbox
from vless_shopbot_core.errors import NotFound
from vless_shopbot_core.models import Button, Outgoing, OwnerEvent, ShopScope
from vless_shopbot_core.operations import OperationFilter, Resolution
from vless_shopbot_core.settings import InstallSettings
from vless_shopbot_core.settings.schema import TelegramInstall
from vless_shopbot_infrastructure.db import Account, Database, Job, Setting

from .harness import ManualClock
from .races import race

SCOPE = ShopScope(
    shop_id="example-instance", bot_id="shop", bot_code="std001", tg_bot_id=7_100_000_001
)
FOREIGN = ShopScope(
    shop_id="other-instance", bot_id="shop", bot_code="std002", tg_bot_id=7_100_000_002
)
OWNER_CHAT = 7_000_000_001
MESSAGE = Outgoing(
    text="Подписка <b>«Example VPN»</b> готова.",
    buttons=(
        (Button(text="Продлить", callback_data="a:renew:example", style="primary"),),
        (Button(text="Скопировать", copy_text="https://t.me/example_bot?start=ref_example"),),
    ),
)
EVENT = OwnerEvent(
    kind="withdrawal_requested", subject_id="example-withdrawal", details=(("Сумма", "500 ₽"),)
)
METHOD = SendMessage(chat_id=1, text="example")
TOKEN = "1234567890:" + "a" * 35
OTHER_TOKEN = "1234567890:" + "b" * 35


class InstallSource:
    def __init__(self, install: InstallSettings):
        self.value = install

    async def install(self):
        return self.value, ()


class FakeBot:
    """Records `send_message`; raises the queued errors first, one per call.

    A bot whose token Telegram refuses (`valid=False`) gets 401 on every call, `getMe` too.
    """

    def __init__(self, token=TOKEN, valid=True):
        self.token, self.valid = token, valid
        self.sent, self.errors, self.probes = [], [], 0

    def _check(self):
        if not self.valid:
            raise TelegramUnauthorizedError(METHOD, "Unauthorized")

    async def send_message(self, chat_id, text, **kwargs):
        self._check()
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append((chat_id, text, kwargs))

    async def get_me(self):
        self.probes += 1
        self._check()


@pytest.fixture
def shop(standalone_database):
    db = Database(standalone_database)
    ctx = StandaloneContext(db=db, scope=SCOPE, clock=ManualClock(), env={}, bot=FakeBot())
    install(ctx)
    yield ctx, outbox.make(ctx)
    db.engine.dispose()


def install(ctx, token=TOKEN):
    telegram = TelegramInstall(token=token, admin_ids=[OWNER_CHAT, 7_000_000_002])
    ctx.ports["settings"] = InstallSource(InstallSettings(telegram=telegram))


def queue(ctx):
    return jobs.operations(ctx)


def customer(ctx, telegram_id=900_001) -> str:
    with ctx.db.transaction() as session:
        account = Account(telegram_id=telegram_id)
        session.add(account)
        session.flush()
        return str(account.id)


def rows(ctx):
    with ctx.db.transaction() as session:
        return session.scalars(
            select(Job).where(Job.kind == outbox.KIND).order_by(outbox.ACCEPTED)
        ).all()


async def test_a_key_queues_one_message_per_recipient(shop):
    ctx, port = shop
    first, second = customer(ctx), customer(ctx, 900_002)
    await port.to_customer(SCOPE, first, MESSAGE, "example-key")
    await port.to_customer(SCOPE, first, MESSAGE, "example-key")
    await port.to_customer(SCOPE, second, MESSAGE, "example-key")
    await port.to_owner(SCOPE, EVENT, "example-key")
    await port.to_owner(SCOPE, EVENT, "example-key")
    queued = rows(ctx)
    assert [(r.payload["to"], r.payload.get("customer_id")) for r in queued] == [
        ("customer", first),
        ("customer", second),
        ("owner", None),
    ]
    assert {r.state for r in queued} == {"queued"}


async def test_concurrent_repeats_queue_once(shop):
    ctx, port = shop
    c = customer(ctx)
    outcomes = await race(
        lambda: port.to_customer(SCOPE, c, MESSAGE, "example-race"),
        lambda: port.to_customer(SCOPE, c, MESSAGE, "example-race"),
    )
    assert all(o.ok for o in outcomes), outcomes
    assert len(rows(ctx)) == 1


async def test_unknown_or_foreign_customer_is_not_found(shop):
    ctx, port = shop
    c = customer(ctx)
    for scope, customer_id in ((SCOPE, "999999"), (SCOPE, "not-a-number"), (FOREIGN, c)):
        with pytest.raises(NotFound):
            await port.to_customer(scope, customer_id, MESSAGE, "example-key")
    with pytest.raises(NotFound):
        await port.to_owner(FOREIGN, EVENT, "example-key")
    assert rows(ctx) == []


async def test_delivery_sends_html_with_buttons_once(shop):
    ctx, port = shop
    c = customer(ctx)
    await port.to_customer(SCOPE, c, MESSAGE, "example-key")
    await port.to_owner(SCOPE, EVENT, "example-key")
    assert await port.deliver_due() == 2
    assert await port.deliver_due() == 0
    (chat, text, kwargs), (owner_chat, owner_text, _) = ctx.bot.sent
    assert (chat, text, kwargs["parse_mode"]) == (900_001, MESSAGE.text, "HTML")
    [[button], [copy]] = kwargs["reply_markup"].inline_keyboard
    assert (button.text, button.callback_data, button.style) == (
        "Продлить",
        "a:renew:example",
        "primary",
    )
    assert copy.copy_text is not None
    assert copy.copy_text.text == "https://t.me/example_bot?start=ref_example"
    assert kwargs["link_preview_options"].is_disabled
    assert owner_chat == OWNER_CHAT
    assert "Новая заявка на вывод" in owner_text and "Сумма: 500 ₽" in owner_text
    assert "example-withdrawal" in owner_text
    assert {r.state for r in rows(ctx)} == {"sent"}


async def test_temporary_errors_keep_the_message_until_it_is_sent(shop):
    ctx, port = shop
    c = customer(ctx)
    await port.to_customer(SCOPE, c, MESSAGE, "example-key")
    ctx.bot.errors = [
        TelegramRetryAfter(METHOD, "Too Many Requests", 30),
        TelegramNetworkError(METHOD, "example timeout"),
    ]
    assert await port.deliver_due() == 0
    [row] = rows(ctx)
    assert (row.state, row.last_error) == ("queued", "telegram_rate_limited")
    assert row.available_at == ctx.clock.now() + timedelta(seconds=30)
    assert await port.deliver_due() == 0, "not due before retry_after"
    ctx.clock.advance(timedelta(seconds=30))
    assert await port.deliver_due() == 0
    [row] = rows(ctx)
    assert (row.state, row.last_error) == ("queued", "telegram_temporary_failure")
    ctx.clock.advance(timedelta(minutes=5))
    assert await port.deliver_due() == 1
    assert [chat for chat, *_ in ctx.bot.sent] == [900_001]


async def test_a_sender_that_died_mid_send_is_replaced_after_the_lease(shop):
    ctx, port = shop
    c = customer(ctx)
    await port.to_customer(SCOPE, c, MESSAGE, "example-key")
    claimed = port._claim(10, OWNER_CHAT)  # claimed, then the process died before sending
    assert len(claimed) == 1 and await port.deliver_due() == 0
    ctx.clock.advance(outbox.LEASE)
    assert await port.deliver_due() == 1


async def test_blocked_bot_marks_the_account_and_stops(shop):
    ctx, port = shop
    c = customer(ctx)
    await port.to_customer(SCOPE, c, MESSAGE, "first")
    ctx.bot.errors = [TelegramForbiddenError(METHOD, "Forbidden: bot was blocked by the user")]
    await port.deliver_due()
    await port.to_customer(SCOPE, c, MESSAGE, "second")
    await port.deliver_due()
    assert [(r.state, r.last_error) for r in rows(ctx)] == [
        ("blocked", "telegram_blocked"),
        ("blocked", "telegram_blocked"),
    ]
    with ctx.db.transaction() as session:
        assert session.get(Account, int(c)).telegram_notifications_blocked
    assert ctx.bot.sent == []


def pause_records(ctx):
    return [r for r in queue(ctx).list(OperationFilter()).records if r.id == "outbox:paused"]


async def test_a_refused_token_pauses_the_bot_until_it_runs_with_another(shop):
    ctx, port = shop
    c = customer(ctx)
    await port.to_customer(SCOPE, c, MESSAGE, "first")
    await port.to_customer(SCOPE, c, MESSAGE, "second")
    ctx.bot.valid = False
    assert await port.deliver_due() == 0
    assert [(r.state, r.last_error, r.attempts) for r in rows(ctx)] == [
        ("queued", "telegram_auth_failed", 0)
    ] * 2
    [paused] = pause_records(ctx)
    assert (paused.kind, paused.state) == ("delivery", "blocked")
    for _ in range(3):
        ctx.clock.advance(outbox.PROBE_INTERVAL)
        assert await port.deliver_due() == 0
    assert ctx.bot.probes == 3, "a probe per interval, the first one at once"
    assert {(r.state, r.attempts) for r in rows(ctx)} == {("queued", 0)}, "nothing is used up"
    # The owner saves a new token; this process still sends with the old one.
    install(ctx, token=OTHER_TOKEN)
    assert await port.deliver_due() == 0 and len(pause_records(ctx)) == 1
    # After a restart the bot runs with the new token: the pause of the old one does not hold.
    ctx.bot = FakeBot(token=OTHER_TOKEN)
    assert await outbox.make(ctx).deliver_due() == 2
    assert pause_records(ctx) == [], "the pause left the queue"


async def test_a_false_401_is_lifted_by_get_me(shop):
    ctx, port = shop
    c = customer(ctx)
    await port.to_customer(SCOPE, c, MESSAGE, "first")
    ctx.bot.errors = [TelegramUnauthorizedError(METHOD, "Unauthorized")]
    assert await port.deliver_due() == 0 and len(pause_records(ctx)) == 1
    assert await port.deliver_due() == 1, "the first round of the process asks getMe at once"
    assert ctx.bot.probes == 1 and pause_records(ctx) == []
    await port.to_customer(SCOPE, c, MESSAGE, "second")
    ctx.bot.errors = [TelegramUnauthorizedError(METHOD, "Unauthorized")]
    assert await port.deliver_due() == 0
    assert await port.deliver_due() == 0, "later probes wait for the interval"
    ctx.clock.advance(outbox.PROBE_INTERVAL)
    assert await port.deliver_due() == 1 and ctx.bot.probes == 2


async def test_resolving_the_pause_retries_and_a_new_401_brings_it_back(shop):
    ctx, port = shop
    c = customer(ctx)
    await port.to_customer(SCOPE, c, MESSAGE, "first")
    ctx.bot.valid = False
    await port.deliver_due()
    [paused] = pause_records(ctx)
    queue(ctx).resolve(Resolution("delivery", paused.id, paused.token, "owner"))
    assert pause_records(ctx) == []
    assert await port.deliver_due() == 0  # the pause lifts, the send gets 401 again
    [again] = pause_records(ctx)
    assert again.token != paused.token and not again.resolved
    [row] = rows(ctx)
    assert (row.state, row.attempts) == ("queued", 0)
    ctx.bot.valid = True
    queue(ctx).resolve(Resolution("delivery", again.id, again.token, "owner"))
    assert await port.deliver_due() == 1


async def test_rejected_message_fails_and_others_go_on(shop):
    ctx, port = shop
    c = customer(ctx)
    await port.to_customer(SCOPE, c, MESSAGE, "first")
    await port.to_customer(SCOPE, c, MESSAGE, "second")
    ctx.bot.errors = [TelegramBadRequest(METHOD, "Bad Request: can't parse entities")]
    assert await port.deliver_due() == 1
    failed, sent = rows(ctx)
    assert [(r.state, r.last_error) for r in (failed, sent)] == [
        ("failed", "telegram_rejected"),
        ("sent", None),
    ]
    [record] = queue(ctx).list(OperationFilter(kinds=("delivery",))).records
    assert (record.id, record.state) == ("outbox:" + failed.id, "failed")
    assert ("Получатель", f"пользователь {c}") in record.details and record.can_resolve


async def test_owner_event_waits_for_an_admin_id(shop):
    ctx, port = shop
    ctx.ports["settings"] = InstallSource(InstallSettings())
    await port.to_owner(SCOPE, EVENT, "example-key")
    assert await port.deliver_due() == 0
    [row] = rows(ctx)
    assert (row.state, row.last_error, row.attempts) == ("queued", "owner_chat_missing", 0)
    ctx.ports["settings"] = InstallSource(
        InstallSettings(telegram=TelegramInstall(admin_ids=[OWNER_CHAT]))
    )
    ctx.clock.advance(outbox.NO_OWNER_DELAY)
    assert await port.deliver_due() == 1


async def test_waits_do_not_use_up_attempts(shop):
    ctx, port = shop
    c = customer(ctx)
    await port.to_customer(SCOPE, c, MESSAGE, "example-key")
    for _ in range(20):
        ctx.bot.errors = [TelegramRetryAfter(METHOD, "Too Many Requests", 60)]
        await port.deliver_due()
        ctx.clock.advance(timedelta(minutes=1))
    [row] = rows(ctx)
    assert (row.state, row.attempts) == ("queued", 0)
    ctx.bot.errors = [TelegramNetworkError(METHOD, "example timeout")]
    await port.deliver_due()
    [row] = rows(ctx)
    assert (row.state, row.attempts) == ("queued", 1), "one network error after waits"


async def test_temporary_errors_retry_for_two_days_then_fail_visibly(shop):
    ctx, port = shop
    c = customer(ctx)
    await port.to_customer(SCOPE, c, MESSAGE, "example-key")
    hours = 0
    while hours <= 49:
        ctx.bot.errors = [TelegramNetworkError(METHOD, "example timeout")]
        await port.deliver_due()
        [row] = rows(ctx)
        if hours <= 48:
            assert row.state == "queued", f"still retried after {hours} h"
        ctx.clock.advance(timedelta(hours=1))
        hours += 1
    [row] = rows(ctx)
    assert (row.state, row.last_error) == ("failed", "telegram_temporary_failure")
    [record] = queue(ctx).list(OperationFilter()).records
    assert record.id == "outbox:" + row.id and record.kind == "delivery"


async def test_owner_chat_refusal_is_visible(shop):
    ctx, port = shop
    await port.to_owner(SCOPE, EVENT, "example-key")
    ctx.bot.errors = [TelegramForbiddenError(METHOD, "Forbidden: bot was blocked by the user")]
    await port.deliver_due()
    [record] = queue(ctx).list(OperationFilter()).records
    assert record.state == "blocked" and ("Получатель", "владелец") in record.details


async def test_a_customer_back_since_the_claim_is_not_marked_blocked(shop):
    ctx, port = shop
    c = customer(ctx)
    await port.to_customer(SCOPE, c, MESSAGE, "example-key")

    async def blocked_after_the_customer_wrote(chat_id, text, **kwargs):
        # The customer writes to the bot while this send is in flight.
        with ctx.db.transaction() as session:
            session.add(Setting(key=f"telegram-activity:{c}", value={"generation": "new"}))
        raise TelegramForbiddenError(METHOD, "Forbidden: bot was blocked by the user")

    ctx.bot.send_message = blocked_after_the_customer_wrote
    await port.deliver_due()
    [row] = rows(ctx)
    assert row.state == "blocked"
    with ctx.db.transaction() as session:
        assert not session.get(Account, int(c)).telegram_notifications_blocked


async def test_no_bot_sends_nothing(shop):
    ctx, port = shop
    await port.to_owner(SCOPE, EVENT, "example-key")
    ctx.bot = None
    assert await port.deliver_due() == 0
    assert [r.state for r in rows(ctx)] == ["queued"]


async def test_owner_events_go_to_the_owner_while_the_owner_is_an_admin(shop):
    """L5 (row 3.7): the owner of the running process, not whoever is first in the list now."""
    ctx, port = shop
    ctx.extra[outbox.OWNER_KEY] = "7000000002"
    await port.to_owner(SCOPE, EVENT, "example-owner-1")
    assert await port.deliver_due() == 1
    assert [chat for chat, _, _ in ctx.bot.sent] == [7_000_000_002]

    # The owner was removed from the list without a restart: the first admin gets the events.
    telegram = TelegramInstall(token=TOKEN, admin_ids=[OWNER_CHAT, 7_000_000_003])
    ctx.ports["settings"] = InstallSource(InstallSettings(telegram=telegram))
    await port.to_owner(SCOPE, EVENT, "example-owner-2")
    assert await port.deliver_due() == 1
    assert [chat for chat, _, _ in ctx.bot.sent] == [7_000_000_002, OWNER_CHAT]


async def test_without_an_owner_of_the_process_owner_events_go_to_the_first_admin(shop):
    ctx, port = shop
    await port.to_owner(SCOPE, EVENT, "example-owner-3")
    assert await port.deliver_due() == 1
    assert [chat for chat, _, _ in ctx.bot.sent] == [OWNER_CHAT]


# --- old owner events expire, customer messages never do (row 3.7, commit 2) -----------------


async def test_an_owner_event_older_than_a_day_is_not_sent(shop, caplog):
    ctx, port = shop
    ticket = OwnerEvent(kind="support_ticket", subject_id="t-1")
    await port.to_owner(SCOPE, EVENT, "example-old-1")
    await port.to_owner(SCOPE, ticket, "example-old-2")
    await port.to_owner(SCOPE, EVENT, "example-old-3")
    ctx.clock.advance(timedelta(hours=25))
    caplog.set_level("INFO", logger=outbox.__name__)
    titles = outbox.OWNER_TITLES
    key = f"outbox:expired:{ctx.clock.now().date().isoformat()}"

    assert await port.deliver_due(limit=1) == 0
    with ctx.db.transaction() as session:
        first = jobs.stored_record(session, "delivery", key)
    assert first.state == "expired" and first.can_resolve
    assert dict(first.details) == {titles["withdrawal_requested"]: "1"}

    # A later expiry the same day adds to the same record and keeps its token: one alert a day.
    assert await port.deliver_due() == 0
    with ctx.db.transaction() as session:
        second = jobs.stored_record(session, "delivery", key)
    assert second.token == first.token
    assert dict(second.details) == {
        titles["support_ticket"]: "1",
        titles["withdrawal_requested"]: "2",
    }
    assert ctx.bot.sent == []
    assert {row.state for row in rows(ctx)} == {"expired"}
    lines = [r.getMessage() for r in caplog.records if "result=expired" in r.getMessage()]
    assert sorted(lines) == [
        "operation=outbox result=expired kind=support_ticket age_h=25",
        "operation=outbox result=expired kind=withdrawal_requested age_h=25",
        "operation=outbox result=expired kind=withdrawal_requested age_h=25",
    ]


async def test_an_owner_event_of_a_day_is_still_sent(shop):
    ctx, port = shop
    await port.to_owner(SCOPE, EVENT, "example-fresh")
    ctx.clock.advance(timedelta(hours=23, minutes=59))
    assert await port.deliver_due() == 1
    assert [chat for chat, _, _ in ctx.bot.sent] == [OWNER_CHAT]


async def test_customer_messages_never_expire(shop):
    ctx, port = shop
    c = customer(ctx)
    await port.to_customer(SCOPE, c, MESSAGE, "example-late")
    ctx.clock.advance(timedelta(days=30))
    assert await port.deliver_due() == 1
    assert [chat for chat, _, _ in ctx.bot.sent] == [900_001]


async def test_each_send_has_its_own_timeout(shop):
    ctx, port = shop
    await port.to_owner(SCOPE, EVENT, "example-timeout")
    assert await port.deliver_due() == 1
    [(_, _, kwargs)] = ctx.bot.sent
    assert kwargs["request_timeout"] == outbox.SEND_TIMEOUT == 10


@given(
    to=st.sampled_from(["owner", "customer"]),
    age=st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=60)),
)
def test_only_owner_events_older_than_a_day_expire(to, age):
    from datetime import UTC, datetime

    moment = datetime(2026, 12, 6, 12, tzinfo=UTC)
    payload = {"to": to, "accepted_at": (moment - age).isoformat()}
    assert outbox.expired(payload, moment) == (to == "owner" and age > timedelta(hours=24))


# --- review of 632d26d: a round never stops mid-send, a poison row fails alone --------------


class SlowBot(FakeBot):
    """Each send takes `delay` seconds of the `SendClock`, as a slow Telegram does."""

    def __init__(self, clock, delay):
        super().__init__()
        self.clock, self.delay = clock, delay

    async def send_message(self, chat_id, text, **kwargs):
        self.clock.spend(self.delay)
        await super().send_message(chat_id, text, **kwargs)


async def test_a_round_claims_only_what_fits_its_budget_and_leaves_nothing_sending(
    shop, monkeypatch
):
    from .installation import SendClock

    ctx, port = shop
    clock = SendClock(monkeypatch, outbox)
    ctx.bot = SlowBot(clock, 0.09)
    for n in range(6):
        await port.to_owner(SCOPE, EVENT, f"example-slow-{n}")
    # Three send timeouts of 0.1 s fit a budget of 0.35 s: three are claimed; after them
    # 0.08 s is left, less than one timeout, so the rest stay queued and untouched.
    assert await port.deliver_due(deadline=clock.now + 0.35, send_timeout=0.1) == 3
    states = sorted(row.state for row in rows(ctx))
    assert states == ["queued"] * 3 + ["sent"] * 3
    assert all(row.attempts == 0 for row in rows(ctx) if row.state == "queued")


async def test_a_send_that_would_pass_the_deadline_is_released_not_left_leased(shop, monkeypatch):
    from .installation import SendClock

    ctx, port = shop
    clock = SendClock(monkeypatch, outbox)
    ctx.bot = SlowBot(clock, 0.26)  # slower than the slots assumed
    for n in range(3):
        await port.to_owner(SCOPE, EVENT, f"example-late-{n}")
    assert await port.deliver_due(deadline=clock.now + 0.35, send_timeout=0.1) == 1
    assert sorted(row.state for row in rows(ctx)) == ["queued", "queued", "sent"]
    queued = [row for row in rows(ctx) if row.state == "queued"]
    assert all(row.available_at <= ctx.clock.now() and row.attempts == 0 for row in queued)


async def test_a_row_that_cannot_be_sent_fails_alone_and_the_others_go(shop, monkeypatch, caplog):
    ctx, port = shop
    c = customer(ctx)
    poison = Outgoing(text="Example VPN", buttons=((Button(text="x", callback_data="a:poison"),),))
    await port.to_customer(SCOPE, c, poison, "example-poison")
    await port.to_customer(SCOPE, c, MESSAGE, "example-fine")
    real = ctx.bot.send_message

    async def send(chat_id, text, **kwargs):
        markup = kwargs.get("reply_markup")
        if markup and markup.inline_keyboard[0][0].callback_data == "a:poison":
            raise ValueError("cannot build this message")
        await real(chat_id, text, **kwargs)

    monkeypatch.setattr(ctx.bot, "send_message", send)
    caplog.set_level("ERROR")
    assert await port.deliver_due() == 1
    assert [text for _, text, _ in ctx.bot.sent] == [MESSAGE.text]
    [bad] = [row for row in rows(ctx) if row.state != "sent"]
    assert (bad.state, bad.attempts) == ("queued", 1)
    assert any("error_type=ValueError" in r.getMessage() for r in caplog.records)
    assert not any("cannot build" in r.getMessage() for r in caplog.records)
    ctx.clock.advance(jobs.GIVE_UP_AFTER + timedelta(minutes=1))
    assert await port.deliver_due() == 0
    [bad] = [row for row in rows(ctx) if row.state != "sent"]
    assert bad.state == "failed"
    with ctx.db.transaction() as session:
        assert jobs.stored_record(session, "delivery", "outbox:" + bad.id) is not None
