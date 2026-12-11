"""Standalone build of the core `ShopApp`, the only bot of an installation (plan 3.4, rows 3.1, 3.8)."""

from __future__ import annotations

from types import SimpleNamespace

import fakeredis
import pytest
from aiogram import Bot, F
from aiogram.filters import Command
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.fsm.storage.redis import RedisEventIsolation
from aiogram.types import CallbackQuery, Message
from core.test_app import FakeSession, message, press, successful_payment

from shop_bot.standalone.compose import (
    FLAG_ENV,
    StandaloneShop,
    application_for,
    compose,
    context_for,
    conversation_storage,
)
from shop_bot.standalone.outbox import OWNER_KEY
from shop_bot.standalone.safety import GuardedSession
from shop_bot.standalone.store import COMMERCE_KEY
from vless_shopbot_core.app import ShopApp
from vless_shopbot_core.conversations import OnAction
from vless_shopbot_core.errors import TemporaryFailure
from vless_shopbot_core.testing import data

from .installation import CONTROLLER_TOKEN
from .installation import no_network as _no_network


def dummy_screen(seen):
    def register(router, deps):
        @router.message(Command("start"))
        async def start(message: Message, ctx):
            seen.append(ctx)
            await ctx.send("меню", [[ctx.button("Дальше", "next")]])

        @router.callback_query(OnAction("next"))
        async def next_(query: CallbackQuery, ctx):
            await ctx.show("дальше")

    return register


async def test_compose_serves_the_installation_bot_on_postgres(standalone_harness):
    scope = await standalone_harness.new_shop()
    ctx = standalone_harness.shop(scope).ctx
    seen = []
    app = compose(ctx, storage=MemoryStorage(), screens=[dummy_screen(seen)])
    assert isinstance(app, ShopApp)
    assert isinstance(app.dispatcher.fsm.events_isolation, SimpleEventIsolation)
    bot = Bot(f"{scope.tg_bot_id}:example-token", session=FakeSession())
    update = message("/start")

    await app.feed(bot, update)

    [got] = seen
    assert got.scope == scope
    assert got.settings.brand.name == data.settings().brand.name
    assert got.customer.tg_user_id == 501
    assert got.request_key() == f"tg:shop:{update['update_id']}"
    again = []
    await compose(ctx, storage=MemoryStorage(), screens=[dummy_screen(again)]).feed(
        bot, message("/start")
    )
    assert again[0].customer.id == got.customer.id  # the same row in Postgres

    # Another bot token is not this installation's bot.
    stranger = Bot("7999999999:example-token", session=FakeSession())
    await app.feed(stranger, message("/start"))
    assert len(seen) == 1
    await app.close()


async def _core_runtime(standalone_harness):
    """A runtime with what `application_for` reads, over a standalone shop; its scope."""
    scope = await standalone_harness.new_shop()
    shop = standalone_harness.shop(scope)
    policy = SimpleNamespace(
        production=True,
        scope=SimpleNamespace(bot_id=str(scope.tg_bot_id)),
        require=lambda *args: None,
    )
    runtime = SimpleNamespace(
        db=shop.db,
        instance_id=scope.shop_id,
        redis=shop.ctx.redis,
        policy=policy,
        commerce=shop.ctx.extra[COMMERCE_KEY],
    )
    return runtime, scope


async def test_flag_on_builds_the_core_app_with_redis_state(standalone_harness):
    runtime, scope = await _core_runtime(standalone_harness)
    redis = fakeredis.FakeAsyncRedis()
    session = FakeSession()
    bot = Bot(f"{scope.tg_bot_id}:example-token", session=session)

    application = application_for(runtime, bot, env={FLAG_ENV: "1"}, redis=redis)

    assert isinstance(application, StandaloneShop)
    assert isinstance(bot.session, GuardedSession)
    assert application.ctx.scope.bot_code == context_for(runtime, bot, {}).scope.bot_code
    assert application.ctx.scope.tg_bot_id == scope.tg_bot_id
    assert application.conversations.redis is redis
    assert application.ctx.extra[COMMERCE_KEY] is runtime.commerce
    # The default screens answer /start (row 3.2): one message to the customer, nothing else.
    await application.dispatcher.feed_update(bot, _update(bot, "/start"))
    assert [type(call).__name__ for call in session.calls] == ["SendMessage"]
    await application.app.close()


IGNORED = "operation=startup warning=SHOPBOT_CORE_APP_ignored"


@pytest.mark.parametrize(
    "env, warns",
    [
        ({}, False),
        ({FLAG_ENV: ""}, False),
        ({FLAG_ENV: "1"}, False),
        ({FLAG_ENV: " On "}, False),
        ({FLAG_ENV: "0"}, True),
        ({FLAG_ENV: "false"}, True),
        ({FLAG_ENV: "maybe"}, True),
    ],
)
async def test_the_flag_is_ignored_and_an_off_value_warns_once(
    standalone_harness, caplog, env, warns
):
    """Row 3.8, Q1 a: the core always runs; `SHOPBOT_CORE_APP=0` only logs a fixed line."""
    runtime, scope = await _core_runtime(standalone_harness)
    bot = Bot(f"{scope.tg_bot_id}:example-token", session=FakeSession())
    with caplog.at_level("WARNING", logger="shop_bot.standalone.compose"):
        application = application_for(runtime, bot, env=env, redis=fakeredis.FakeAsyncRedis())
    try:
        assert isinstance(application, StandaloneShop)
        lines = [r.getMessage() for r in caplog.records if r.name == "shop_bot.standalone.compose"]
        assert lines == ([IGNORED] if warns else [])
    finally:
        await application.app.close()


def _update(bot, text):
    from aiogram.types import Update

    return Update.model_validate(message(text), context={"bot": bot})


async def test_conversation_keys_carry_the_installation_and_the_bot(standalone_harness):
    scope = await standalone_harness.new_shop()
    ctx = standalone_harness.shop(scope).ctx
    redis = fakeredis.FakeAsyncRedis()
    seen = []
    app = compose(ctx, storage=conversation_storage(redis, ctx), screens=[dummy_screen(seen)])
    bot = Bot(f"{scope.tg_bot_id}:example-token", session=FakeSession())

    # Updates of one user are serialized by a Redis lock, not a lock in process memory.
    assert isinstance(app.dispatcher.fsm.events_isolation, RedisEventIsolation)
    await app.feed(bot, message("/start"))
    keys = [key.decode() for key in await redis.keys("*")]
    assert keys == [f"shopbot:{scope.shop_id}:conversations:{scope.tg_bot_id}:501:501:data"]
    assert 0 < await redis.ttl(keys[0]) <= 900

    # The stored menu is read back by the next update.
    callback = bot.session.sent()[-1].reply_markup.inline_keyboard[0][0].callback_data
    await app.feed(bot, press(callback))
    assert bot.session.sent()[-1].text == "дальше"
    await app.close()


# --- the real controller path (BotController._serve_webhook) ----------------------------------

# `running_installation` is a fixture of tests/standalone/installation.py (conftest).


async def _start_shop_bot():
    import asyncio

    from shop_bot.bot_controller import BotController

    controller = BotController()
    controller.set_loop(asyncio.get_running_loop())
    result = await controller.start("shop")
    assert result["status"] == "success", result
    return controller


@pytest.mark.parametrize("flag", [None, "0"])
async def test_controller_uses_the_core_app_without_the_flag_or_with_it_off(
    running_installation, monkeypatch, flag
):
    """Row 3.8: the old `BotApplication` is gone; the controller runs the core, its due jobs
    and the delivery of outbox rows and device alerts, whatever the flag says."""
    import asyncio

    if flag is None:
        monkeypatch.delenv(FLAG_ENV, raising=False)
    else:
        monkeypatch.setenv(FLAG_ENV, flag)
    controller = await _start_shop_bot()
    try:
        application = controller.applications["shop"]
        assert isinstance(application, StandaloneShop)
        assert controller.dispatchers["shop"] is application.app.dispatcher
        names = {task.get_name() for task in asyncio.all_tasks()}
        assert {"core-jobs", "outbox-delivery"} <= names, names
        assert "owner-alerts" not in names
    finally:
        await controller.close()


async def test_controller_uses_the_core_app_with_the_flag(running_installation, monkeypatch):
    from aiogram.client.session.aiohttp import AiohttpSession
    from sqlalchemy import select

    from vless_shopbot_infrastructure.db import Account

    monkeypatch.setenv(FLAG_ENV, "1")
    sent = []

    async def answer_messages(self, bot, method, timeout=None):
        # The start screen of row 3.2 is the only Telegram call of the update.
        if type(method).__name__ != "SendMessage":
            return await _no_network(self, bot, method, timeout)
        sent.append(method)
        return Message.model_validate(
            {
                "message_id": 1,
                "date": 1791384304,
                "chat": {"id": method.chat_id, "type": "private"},
                "text": method.text,
            },
            context={"bot": bot},
        )

    monkeypatch.setattr(AiohttpSession, "make_request", answer_messages)
    controller = await _start_shop_bot()
    try:
        application = controller.applications["shop"]
        assert isinstance(application, StandaloneShop)
        assert controller.dispatchers["shop"] is application.app.dispatcher
        assert application.ctx.scope.shop_id == str(running_installation.instance_id)
        assert application.ctx.scope.tg_bot_id == 700001
        # Owner events go to the owner this process started with (row 3.7, L5).
        assert application.ctx.extra[OWNER_KEY] == "101"

        # An update goes through the core middleware: the customer is touched in Postgres.
        await controller._feed_update("shop", message("/start", uid=777001))
        with running_installation.db.transaction() as session:
            assert session.scalar(select(Account.id).where(Account.telegram_id == 777001))
        assert [call.chat_id for call in sent] == [777001]
    finally:
        await controller.close()


# --- outages while the context is built are temporary (spec 8.5) ---------------------------------


def paid_screen(recorded):
    def register(router, deps):
        @router.message(F.successful_payment)
        async def paid(message: Message, ctx):
            recorded.append(message.successful_payment.telegram_payment_charge_id)

    return register


async def test_database_outage_in_settings_repeats_the_update(standalone_harness, monkeypatch):
    from sqlalchemy.exc import OperationalError

    from shop_bot.standalone import settings as standalone_settings

    scope = await standalone_harness.new_shop()
    ctx = standalone_harness.shop(scope).ctx
    recorded = []
    app = compose(ctx, storage=MemoryStorage(), screens=[paid_screen(recorded)])
    bot = Bot(f"{scope.tg_bot_id}:example-token", session=FakeSession())

    def outage(*args, **kwargs):
        raise OperationalError("SELECT 1", {}, Exception("server closed the connection"))

    monkeypatch.setattr(standalone_settings, "_snapshot", outage)
    with pytest.raises(TemporaryFailure):
        await app.feed(bot, successful_payment())
    assert recorded == []
    assert bot.session.calls == []

    monkeypatch.undo()
    await app.feed(bot, successful_payment())  # the repeat is recorded
    assert recorded == ["charge-1"]
    await app.close()


async def test_redis_outage_repeats_the_update(standalone_harness):
    scope = await standalone_harness.new_shop()
    ctx = standalone_harness.shop(scope).ctx
    server = fakeredis.FakeServer()
    recorded = []
    app = compose(
        ctx,
        storage=conversation_storage(fakeredis.FakeAsyncRedis(server=server), ctx),
        screens=[paid_screen(recorded)],
    )
    bot = Bot(f"{scope.tg_bot_id}:example-token", session=FakeSession())

    server.connected = False
    with pytest.raises(TemporaryFailure):
        await app.feed(bot, successful_payment())
    assert recorded == []

    server.connected = True
    await app.feed(bot, successful_payment())
    assert recorded == ["charge-1"]
    await app.close()


async def test_the_core_app_runs_due_jobs_and_records_a_kept_stars_payment(standalone_harness):
    """Row 3.5 review M1: the controller's loop calls `run_due_jobs`; a kept fact is recorded."""
    from vless_shopbot_core.models import JobRequest, PaymentFact
    from vless_shopbot_core.testing.contracts._support import customer, new_quote, open_payment

    scope = await standalone_harness.new_shop()
    shop = standalone_harness.shop(scope)
    policy = SimpleNamespace(
        production=True,
        scope=SimpleNamespace(bot_id=str(scope.tg_bot_id)),
        require=lambda *args: None,
    )
    runtime = SimpleNamespace(
        db=shop.db,
        instance_id=scope.shop_id,
        redis=shop.ctx.redis,
        policy=policy,
        commerce=shop.ctx.extra[COMMERCE_KEY],
    )
    bot = Bot(f"{scope.tg_bot_id}:example-token", session=FakeSession())
    application = application_for(
        runtime, bot, env={FLAG_ENV: "1"}, redis=fakeredis.FakeAsyncRedis()
    )
    b = standalone_harness.backends(scope)
    c = await customer(standalone_harness, scope)
    payment = await open_payment(
        b, scope, c, await new_quote(b, scope, c.id, method="stars"), "stars"
    )
    fact = PaymentFact(
        source="stars",
        paid_at=b.clock.now(),
        amount_stars=payment.amount_stars,
        tg_charge_id="stxExampleLoop",
    )
    job = JobRequest(
        kind="stars_scan",
        payment_id=payment.id,
        run_at=b.clock.now(),
        fact=fact,
        payer=c.tg_user_id,
    )
    await b.jobs.schedule(scope, job)
    try:
        assert await application.run_due_jobs() == 1
        assert (await b.payments.for_payer(scope, payment.id, c.tg_user_id)).status == "succeeded"
        assert await standalone_harness.jobs(scope) == []
    finally:
        await application.app.close()


# --- the session guard lets the core's own Telegram calls through (row 3.7, commit 0) ----------


class _MemberTransport(FakeSession):
    """`FakeSession` that answers `getChatMember` (left the channel) and `deleteMessage`."""

    async def make_request(self, bot, method, timeout=None):
        from aiogram.methods import DeleteMessage, GetChatMember, SendInvoice
        from aiogram.types import ChatMemberLeft, User

        if isinstance(method, GetChatMember):
            self.calls.append(method)
            return ChatMemberLeft(user=User(id=method.user_id, is_bot=False, first_name="Пример"))
        if isinstance(method, DeleteMessage):
            self.calls.append(method)
            return True
        if isinstance(method, SendInvoice):
            self.calls.append(method)
            return Message.model_validate(
                {
                    "message_id": 9,
                    "date": 1791384304,
                    "chat": {"id": method.chat_id, "type": "private"},
                },
                context={"bot": bot},
            )
        return await super().make_request(bot, method, timeout)


async def _guarded_shop(standalone_harness):
    scope = await standalone_harness.new_shop()
    shop = standalone_harness.shop(scope)
    required = []
    policy = SimpleNamespace(
        production=True,
        scope=SimpleNamespace(bot_id=str(scope.tg_bot_id)),
        require=lambda capability=None: required.append(capability),
    )
    runtime = SimpleNamespace(
        db=shop.db,
        instance_id=scope.shop_id,
        redis=shop.ctx.redis,
        policy=policy,
        commerce=shop.ctx.extra[COMMERCE_KEY],
    )
    transport = _MemberTransport()
    bot = Bot(f"{scope.tg_bot_id}:example-token", session=transport)
    application = application_for(
        runtime, bot, env={FLAG_ENV: "1"}, redis=fakeredis.FakeAsyncRedis()
    )
    return scope, application, bot, transport, required


async def test_the_guard_lets_the_core_send_a_stars_invoice_and_delete_a_message(
    standalone_harness,
):
    from aiogram.methods import DeleteMessage, SendInvoice
    from aiogram.types import LabeledPrice

    scope, application, bot, transport, required = await _guarded_shop(standalone_harness)
    try:
        required.clear()
        await bot.send_invoice(
            chat_id=501,
            title="Example VPN",
            description="30 дней",
            payload="pay-1",
            currency="XTR",
            prices=[LabeledPrice(label="30 дней", amount=100)],
        )
        assert "financial_apply" in required
        required.clear()
        assert await bot.delete_message(chat_id=501, message_id=7)
        assert required == [None, "notice_telegram"]
        assert [type(call) for call in transport.calls] == [SendInvoice, DeleteMessage]

        # Still only the chats of customers: a group chat is refused before the network.
        for call in (
            bot.send_invoice(
                chat_id=-100500,
                title="Example VPN",
                description="30 дней",
                payload="pay-1",
                currency="XTR",
                prices=[LabeledPrice(label="30 дней", amount=100)],
            ),
            bot.delete_message(chat_id=-100500, message_id=7),
        ):
            with pytest.raises(PermissionError):
                await call
        assert len(transport.calls) == 2
    finally:
        await application.app.close()


async def test_the_guard_checks_the_channel_the_settings_name_now(standalone_harness):
    from aiogram.methods import GetChatMember

    scope, application, bot, transport, required = await _guarded_shop(standalone_harness)
    editor = standalone_harness.settings_editor(scope)
    try:
        await editor.save(
            {"channel.url": "https://t.me/example_vpn_news", "channel.required": True}, "owner"
        )
        await application.dispatcher.feed_update(bot, _update(bot, "/start"))
        # A new channel, no restart: the gate asks about it and the guard lets it through.
        await editor.save({"channel.url": "https://t.me/example_vpn_new"}, "owner")
        await application.dispatcher.feed_update(bot, _update(bot, "/start"))
        checks = [call.chat_id for call in transport.calls if isinstance(call, GetChatMember)]
        assert checks == ["@example_vpn_news", "@example_vpn_new"]
        assert "Подписка на канал" in transport.sent()[-1].text

        # Any other chat is refused: the guard only lets the bot ask about its own channel.
        with pytest.raises(PermissionError):
            await bot.get_chat_member(chat_id="@example_vpn_news", user_id=501)
        with pytest.raises(PermissionError):
            await bot.get_chat_member(chat_id="@example_vpn_new", user_id=-1)
        assert len(checks) == 2
    finally:
        await application.app.close()


# --- one reader of the admin list (row 3.7, commit 1) -----------------------------------------


def test_the_admin_list_is_read_live_with_its_env_override(running_installation, monkeypatch):
    """`IsAdmin`-style reads and `authorize_admin` see an env override and a removal at once."""
    from shop_bot.db.settings import update_setting
    from vless_shopbot_infrastructure.db import Account
    from vless_shopbot_infrastructure.staff_permissions import telegram_admin_ids

    runtime = running_installation
    with runtime.db.transaction() as session:
        accounts = {}
        for telegram_id in (101, 103):
            accounts[telegram_id] = Account(telegram_id=telegram_id)
            session.add(accounts[telegram_id])
        session.flush()
        ids = {telegram_id: account.id for telegram_id, account in accounts.items()}

    update_setting("admin_telegram_id", "101, 103")  # no restart
    assert telegram_admin_ids(runtime.settings) == {101, 103}
    assert runtime.console.authorize_admin(ids[103])

    update_setting("admin_telegram_id", "101")  # 103 removed, still no restart
    assert telegram_admin_ids(runtime.settings) == {101}
    with pytest.raises(Exception, match="."):
        runtime.console.authorize_admin(ids[103])

    # The env variable wins over the stored list, as in the settings screen.
    monkeypatch.setenv("ADMIN_TELEGRAM_ID", "103")
    assert telegram_admin_ids(runtime.settings) == {103}
    assert runtime.console.authorize_admin(ids[103])
    with pytest.raises(Exception, match="."):
        runtime.console.authorize_admin(ids[101])


# --- the delivery task: outbox rows and device alerts (row 3.7, commit 2) ----------------------


class _Sender:
    """Records `send_message`; raises the queued errors first, one per call."""

    def __init__(self):
        self.sent, self.errors = [], []

    async def send_message(self, chat_id, text, **kwargs):
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append((chat_id, text, kwargs))


def _device_alert(runtime, owner_tg=101, username="<b>x</b> & <a>", event=None):
    """An `owner_device_unlink` job as `DeviceModeration` queues it, for the owner `owner_tg`."""
    from uuid import uuid4

    from vless_shopbot_infrastructure.db import Account, Job, now

    with runtime.db.transaction() as session:
        if session.query(Account).filter_by(telegram_id=owner_tg).one_or_none() is None:
            session.add(Account(telegram_id=owner_tg))
        customer = Account(telegram_id=777_100 + len(session.query(Account).all()))
        customer.telegram_username = username
        session.add(customer)
        session.flush()
        event = event or str(uuid4())
        job = Job(
            id=str(uuid4()),
            key="owner-device-unlink:" + event,
            kind="owner_device_unlink",
            account_id=customer.id,
            payload={
                "target_id": str(owner_tg),
                "account_id": str(customer.id),
                "telegram_id": str(customer.telegram_id),
                "telegram_username": username,
                "unlink_event_id": event,
                "device_name": "iPhone <script>",
                "unlink_month": 2,
                "unlink_total": 5,
                "current_warnings": 1,
                "total_warnings": 3,
            },
            state="pending",
            attempts=0,
            available_at=now(),
        )
        session.add(job)
        session.flush()
        return job.id, str(customer.id)


def _job_state(runtime, job_id):
    from vless_shopbot_infrastructure.db import Job

    with runtime.db.transaction() as session:
        return session.get(Job, job_id).state


async def test_device_alerts_go_to_the_owner_with_stable_buttons(running_installation):
    from shop_bot.standalone.telegram_admin.alerts import DeviceAlerts

    runtime = running_installation
    event = "00000000-0000-4000-8000-0000000000e1"
    job_id, customer_id = _device_alert(runtime, event=event)
    bot = _Sender()
    alerts = DeviceAlerts(runtime.console, runtime.commerce, bot, runtime.settings.owner_id)

    assert await alerts.deliver() == 1
    [(chat_id, text, kwargs)] = bot.sent
    assert chat_id == 101
    assert text.startswith("<b>Устройство отвязано</b>")
    assert text.endswith(f"Внутренний ID: <code>{customer_id}</code>")
    assert "<a" not in text.replace("&lt;a", "") and "<script>" not in text
    assert "@&lt;b&gt;x&lt;/b&gt; &amp;" in text
    assert kwargs["request_timeout"] == 10
    buttons = [b for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert [(b.callback_data, b.style) for b in buttons] == [
        (f"a:adm.unlink.warn:{event}", None),
        (f"a:adm.unlink.block:{event}", "danger"),
        (f"a:adm.user:{customer_id}", None),
    ]
    assert all(len(b.callback_data.encode()) <= 64 for b in buttons)
    assert _job_state(runtime, job_id) == "done"
    assert await alerts.deliver() == 0  # sent once


@pytest.mark.parametrize(
    ("error", "state"),
    [
        ("forbidden", "blocked"),
        ("guard", "blocked"),
        ("retry", "pending"),
        ("bad_request", "review"),
    ],
)
async def test_a_failed_device_alert_keeps_the_old_outcomes(running_installation, error, state):
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
    from aiogram.methods import SendMessage

    from shop_bot.standalone.telegram_admin.alerts import DeviceAlerts

    runtime = running_installation
    job_id, _ = _device_alert(runtime)
    method = SendMessage(chat_id=101, text="x")
    bot = _Sender()
    bot.errors.append(
        {
            "forbidden": TelegramForbiddenError(method, "Forbidden: bot was blocked by the user"),
            "guard": PermissionError("refused"),
            "retry": TelegramRetryAfter(method, "Too Many Requests", 30),
            "bad_request": TelegramBadRequest(method, "Bad Request: chat not found"),
        }[error]
    )
    alerts = DeviceAlerts(runtime.console, runtime.commerce, bot, runtime.settings.owner_id)

    assert await alerts.deliver() == 0
    assert _job_state(runtime, job_id) == state
    assert bot.sent == []


async def test_the_delivery_loop_survives_a_round_that_hangs(monkeypatch):
    import asyncio

    from shop_bot.standalone import compose as compose_module

    rounds = []

    class Delivery:
        async def round(self):
            rounds.append(len(rounds))
            if len(rounds) == 1:
                await asyncio.sleep(3600)  # a hung Telegram call
            if len(rounds) == 3:
                raise RuntimeError("database down")
            return 0

    task = asyncio.create_task(
        compose_module.delivery_loop(Delivery(), interval=0.01, timeout=0.05)
    )
    try:
        for _ in range(200):
            if len(rounds) >= 4:
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert len(rounds) >= 4


async def test_the_delivery_constants_are_the_designed_ones():
    from shop_bot.standalone import compose as compose_module

    assert (compose_module.DELIVERY_INTERVAL, compose_module.DELIVERY_TIMEOUT) == (5, 60)
    # The budget leaves the backstop one send timeout and some database time (review of 632d26d).
    assert (compose_module.DELIVERY_BUDGET, compose_module.ALERTS_SHARE) == (45, 1 / 3)
    assert compose_module.DELIVERY_BUDGET + compose_module.SEND_TIMEOUT < 60
    assert (compose_module.OUTBOX_PER_ROUND, compose_module.ALERTS_PER_ROUND) == (20, 10)


async def _queue_owner_event(runtime, key):
    from shop_bot.standalone.outbox import StandaloneOutbox
    from shop_bot.standalone.settings import make as settings_make
    from vless_shopbot_core.models import OwnerEvent, ShopScope

    bot = Bot(CONTROLLER_TOKEN, session=FakeSession())
    ctx = context_for(runtime, bot, {})
    ctx.ports["settings"], _ = settings_make(ctx)
    scope = ShopScope(
        shop_id=ctx.scope.shop_id, bot_id="shop", bot_code=ctx.scope.bot_code, tg_bot_id=700001
    )
    event = OwnerEvent(kind="support_ticket", subject_id="example-ticket")
    await StandaloneOutbox(ctx).to_owner(scope, event, key)


async def test_the_controller_delivers_the_outbox_and_the_device_alerts(
    running_installation, monkeypatch
):
    """The web panel queues outbox rows and the engine device alerts: the delivery task of
    the core bot sends both (row 3.8: one mode)."""
    import asyncio

    from aiogram.client.session.aiohttp import AiohttpSession

    from shop_bot.standalone import compose as compose_module

    monkeypatch.delenv(FLAG_ENV, raising=False)
    monkeypatch.setattr(compose_module, "DELIVERY_INTERVAL", 0.01)
    sent = []

    async def answer(self, bot, method, timeout=None):
        name = type(method).__name__
        if name == "GetMe":
            from aiogram.types import User

            return User(id=700001, is_bot=True, first_name="Example VPN")
        if name != "SendMessage":
            return await _no_network(self, bot, method, timeout)
        sent.append((method.chat_id, method.text, timeout))
        return Message.model_validate(
            {"message_id": 1, "date": 1791384304, "chat": {"id": 101, "type": "private"}},
            context={"bot": bot},
        )

    monkeypatch.setattr(AiohttpSession, "make_request", answer)
    job_id, _ = _device_alert(running_installation)
    await _queue_owner_event(running_installation, "example-delivery")
    controller = await _start_shop_bot()
    try:

        def delivered():
            texts = [text for _, text, _ in sent]
            outbox_sent = any(t.startswith("<b>Новое обращение в поддержку</b>") for t in texts)
            alert_sent = any(t.startswith("<b>Устройство отвязано</b>") for t in texts)
            return outbox_sent and alert_sent and _job_state(running_installation, job_id) == "done"

        for _ in range(300):
            if delivered():
                break
            await asyncio.sleep(0.01)
        assert delivered()
        assert {str(chat) for chat, _, _ in sent} == {"101"}
    finally:
        await controller.close()


@pytest.mark.parametrize(
    "url",
    [
        "https://t.me/example_vpn?utm_source=site",
        "HTTPS://T.ME/example_vpn",
        "https://telegram.me/example_vpn#x",
    ],
)
async def test_a_channel_link_with_a_query_or_capitals_lets_members_in(
    running_installation, monkeypatch, url
):
    """Review of ce1de59: the snapshot, the guard and the core read one channel name."""
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.types import ChatMemberMember, User

    from shop_bot.db.settings import update_setting

    monkeypatch.delenv(FLAG_ENV, raising=False)
    update_setting("channel_url", url)
    update_setting("force_subscription", "true")
    running_installation.configure()
    asked, sent = [], []

    async def answer(self, bot, method, timeout=None):
        name = type(method).__name__
        if name == "GetChatMember":
            asked.append(method.chat_id)
            return ChatMemberMember(user=User(id=method.user_id, is_bot=False, first_name="П"))
        if name == "AnswerCallbackQuery":
            return True
        if name != "SendMessage":
            return await _no_network(self, bot, method, timeout)
        sent.append(method.text)
        return Message.model_validate(
            {"message_id": 1, "date": 1791384304, "chat": {"id": 777003, "type": "private"}},
            context={"bot": bot},
        )

    monkeypatch.setattr(AiohttpSession, "make_request", answer)
    controller = await _start_shop_bot()
    try:
        await controller._feed_update("shop", message("/start", uid=777003))
        assert asked == ["@example_vpn"]
        assert sent and not any("Подписка на канал" in text for text in sent)
    finally:
        await controller.close()


def test_without_a_database_nobody_is_an_admin():
    """Review of 9223f0c: deny by default, never the start snapshot."""
    from shop_bot.port.context import current
    from shop_bot.port.settings import RuntimeSettings

    assert current() is None
    snapshot = SimpleNamespace(admin_telegram_allowlist=("101",), owner_id="101")
    assert RuntimeSettings.current_admin_ids(snapshot) == ()


def test_the_admin_list_reads_the_env_file_like_the_owner(
    running_installation, monkeypatch, tmp_path
):
    """Review of 9223f0c: one env source, `.env` included, as `get_setting` reads it."""
    from vless_shopbot_infrastructure.staff_permissions import telegram_admin_ids

    monkeypatch.delenv("ADMIN_TELEGRAM_ID", raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("ADMIN_TELEGRAM_ID=103\n")
    assert running_installation.settings.current_admin_ids() == ("103",)
    assert telegram_admin_ids(running_installation.settings) == {103}
    monkeypatch.setenv("ADMIN_TELEGRAM_ID", "104")  # the process env wins, as in `Settings`
    assert running_installation.settings.current_admin_ids() == ("104",)


def test_the_start_refuses_admin_ids_without_commas(monkeypatch):
    """Review of 9223f0c: the snapshot and the schema follow one rule, with a clear error."""
    from shop_bot.port import settings as port_settings

    values = {"admin_telegram_id": "101 102", "telegram_bot_token": CONTROLLER_TOKEN}
    monkeypatch.setattr(port_settings, "get_setting", lambda key: values.get(key))
    with pytest.raises(ValueError, match="separated by commas"):
        port_settings.website_settings("example-instance", SimpleNamespace())


async def test_a_bad_admin_list_is_logged_with_the_startup_reason(
    running_installation, monkeypatch, caplog
):
    """Review of c251d61: the log says why the start failed, without the value."""
    import asyncio

    from shop_bot.bot_controller import BotController
    from shop_bot.db.settings import update_setting
    from shop_bot.port.context import install
    from shop_bot.port.runtime import Runtime

    update_setting("admin_telegram_id", "101, -5")
    caplog.set_level("ERROR")
    controller = BotController()
    controller.set_loop(asyncio.get_running_loop())
    try:
        result = await controller.start("shop")
    finally:
        await controller.close()
    assert result["status"] == "error"
    second = Runtime(running_installation.stores)
    try:
        assert second.commerce is None
    finally:
        second.close()
        install(running_installation)
    lines = [r.getMessage() for r in caplog.records if "configur" in r.getMessage()]
    assert len(lines) == 2
    for line in lines:
        assert "reason=Invalid Telegram administrator IDs" in line and "-5" not in line


def test_only_the_fixed_startup_messages_reach_the_log():
    """Any other error may carry a value (a token in a URL): only its type is logged."""
    from shop_bot.port.settings import StartupSettingsError, startup_reason

    assert startup_reason(RuntimeError("redis://:example-secret@example.test")) == "-"
    assert startup_reason(ValueError("example-secret")) == "-"
    assert startup_reason(StartupSettingsError("Configure X")) == "Configure X"


def test_the_start_accepts_leading_zeros_as_the_old_check_did(running_installation):
    """Review of c251d61: `0101` is 101, in the schema, the form and the start alike."""
    from shop_bot.db.settings import update_setting
    from shop_bot.port.settings import website_settings

    update_setting("admin_telegram_id", "0101, 102")
    runtime = running_installation
    settings = website_settings(runtime.instance_id, runtime.stores)
    assert (settings.owner_id, list(settings.admin_telegram_allowlist)) == ("101", ["101", "102"])


# --- review of 632d26d: the round shares its budget, alerts are not starved -----------------


async def test_a_slow_telegram_round_leaves_nothing_sending_and_alerts_still_go(
    running_installation, monkeypatch
):
    from sqlalchemy import select

    from shop_bot.standalone import compose as compose_module
    from shop_bot.standalone import outbox as outbox_module
    from shop_bot.standalone.compose import Delivery
    from shop_bot.standalone.outbox import KIND, StandaloneOutbox
    from shop_bot.standalone.settings import make as settings_make
    from shop_bot.standalone.telegram_admin import alerts as alerts_module
    from shop_bot.standalone.telegram_admin.alerts import DeviceAlerts
    from vless_shopbot_infrastructure.db import Job

    from .installation import SendClock

    runtime = running_installation
    clock = SendClock(monkeypatch, compose_module, outbox_module, alerts_module)

    class Slow(_Sender):
        token = CONTROLLER_TOKEN

        async def send_message(self, chat_id, text, **kwargs):
            clock.spend(0.15)
            await super().send_message(chat_id, text, **kwargs)

        async def get_me(self):
            return None

    bot = Slow()
    alert_ids = [_device_alert(runtime)[0] for _ in range(3)]
    for n in range(12):  # more than the budget can send: 12 sends of 0.15 s are 1.8 s
        await _queue_owner_event(runtime, f"example-slow-{n}")
    ctx = context_for(runtime, Bot(CONTROLLER_TOKEN, session=FakeSession()), {})
    ctx.bot = bot
    ctx.ports["settings"], _ = settings_make(ctx)
    alerts = DeviceAlerts(runtime.console, runtime.commerce, bot, runtime.settings.owner_id)
    delivery = Delivery(
        StandaloneOutbox(ctx), alerts, budget=1.6, send_timeout=0.3, alerts_share=0.25
    )

    started = clock.now
    sent = await delivery.round()
    assert clock.now - started <= 1.6
    with runtime.db.transaction() as session:
        states = list(session.scalars(select(Job.state).where(Job.kind == KIND)))
    # One alert and eight messages: 1.45 s left after the alert, eight sends leave 0.25 s.
    assert "sending" not in states and sent == 9 and states.count("queued") == 4
    # Alerts go first, within their slice (0.4 s: one send timeout of 0.3 s), whatever the backlog;
    # the ones that do not fit are not claimed and wait for the next round.
    assert sorted(_job_state(runtime, job_id) for job_id in alert_ids) == [
        "done",
        "pending",
        "pending",
    ]


async def test_with_the_flag_off_device_alerts_are_sent_once_by_the_delivery_task(
    running_installation, monkeypatch
):
    """Review of 632d26d, row 3.8: with `SHOPBOT_CORE_APP=0` the alert is still sent once,
    by `DeviceAlerts` of the delivery task; nothing else sends it."""
    import asyncio

    from aiogram.client.session.aiohttp import AiohttpSession

    from shop_bot.standalone import compose as compose_module
    from shop_bot.standalone.telegram_admin.alerts import DeviceAlerts

    monkeypatch.setenv(FLAG_ENV, "0")
    monkeypatch.setattr(compose_module, "DELIVERY_INTERVAL", 0.01)
    new_task = []
    real_deliver = DeviceAlerts.deliver

    async def deliver(self, *args, **kwargs):
        new_task.append(1)
        return await real_deliver(self, *args, **kwargs)

    monkeypatch.setattr(DeviceAlerts, "deliver", deliver)
    sent = []

    async def answer(self, bot, method, timeout=None):
        name = type(method).__name__
        if name == "GetMe":
            from aiogram.types import User

            return User(id=700001, is_bot=True, first_name="Example VPN")
        if name != "SendMessage":
            return await _no_network(self, bot, method, timeout)
        sent.append(method.text)
        return Message.model_validate(
            {"message_id": 1, "date": 1791384304, "chat": {"id": 101, "type": "private"}},
            context={"bot": bot},
        )

    monkeypatch.setattr(AiohttpSession, "make_request", answer)
    job_id, _ = _device_alert(running_installation)
    controller = await _start_shop_bot()
    try:
        for _ in range(300):
            if _job_state(running_installation, job_id) == "done":
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)  # several rounds of the delivery task
        assert _job_state(running_installation, job_id) == "done"
        assert sum("Устройство отвязано" in text for text in sent) == 1
        assert new_task
    finally:
        await controller.close()


# --- review of 9ca1182: the core jobs loop goes round, Redis is closed ----------------------------


async def test_the_core_jobs_task_runs_a_job_queued_after_its_first_pass(
    running_installation, monkeypatch
):
    """`core-jobs` is a loop: a job that becomes due after its first pass still runs."""
    import asyncio
    from datetime import UTC, datetime, timedelta

    from shop_bot.standalone import compose as compose_module
    from vless_shopbot_core.models import JobRequest

    monkeypatch.setattr(compose_module, "JOBS_INTERVAL", 0.01)
    passes, handled = [], []
    real_run_due_jobs = StandaloneShop.run_due_jobs

    async def counted(self, *args, **kwargs):
        passes.append(1)
        return await real_run_due_jobs(self, *args, **kwargs)

    async def handle(backends, scope, job):
        handled.append(job.payment_id)

    monkeypatch.setattr(StandaloneShop, "run_due_jobs", counted)
    monkeypatch.setattr(compose_module, "run_job", handle)
    controller = await _start_shop_bot()
    try:
        for _ in range(300):
            if passes:
                break
            await asyncio.sleep(0.01)
        assert passes and handled == []
        application = controller.applications["shop"]
        job = JobRequest(
            kind="payment_check",
            payment_id="example-loop",
            run_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        await application.ctx.port("jobs").schedule(application.ctx.scope, job)
        for _ in range(300):
            if handled:
                break
            await asyncio.sleep(0.01)
        assert handled == ["example-loop"]
    finally:
        await controller.close()


async def test_stopping_the_bot_closes_its_conversation_redis(running_installation):
    controller = await _start_shop_bot()
    closed = []
    try:
        redis = controller.applications["shop"].conversations.redis
        real_aclose = redis.aclose

        async def aclose(*args, **kwargs):
            closed.append(1)
            return await real_aclose(*args, **kwargs)

        redis.aclose = aclose
    finally:
        await controller.close()
    assert closed == [1]


@pytest.mark.parametrize("part", ["standalone_app", "compose"])
async def test_a_failed_build_leaves_no_redis_client_open(standalone_harness, monkeypatch, part):
    """`application_for` closes the client it made when the build fails after it."""
    import asyncio

    import redis.asyncio

    from shop_bot.standalone import compose as compose_module

    runtime, scope = await _core_runtime(standalone_harness)
    runtime.settings = SimpleNamespace(redis_url="redis://example.test/0")
    made, closed = [], []

    class Client(fakeredis.FakeAsyncRedis):
        async def aclose(self, *args, **kwargs):
            closed.append(self)
            return await super().aclose(*args, **kwargs)

    def from_url(*args, **kwargs):
        made.append(Client())
        return made[-1]

    def broken(*args, **kwargs):
        raise RuntimeError("example build failure")

    monkeypatch.setattr(redis.asyncio.Redis, "from_url", from_url)
    monkeypatch.setattr(compose_module, part, broken)
    bot = Bot(f"{scope.tg_bot_id}:example-token", session=FakeSession())
    with pytest.raises(RuntimeError, match="example build failure"):
        application_for(runtime, bot, env={})
    for _ in range(5):
        await asyncio.sleep(0)
    assert closed == made
