"""Stars invoices of the old bot paid after the switch to the core bot (design 3.8, commit 4b).

Until row 3.8 the old app (`BotApplication`) answered stars payments; after the switch the
core's `bot.payments` does. An invoice sent before the switch can be paid after it, and the
restart can fall between the old app's ok to `pre_checkout_query` and Telegram's
`successful_payment`. Each such payment must be recorded and fulfilled exactly once.

The old app's order path is the engine's (`Commerce.quote`, `Commerce.create_order` and the
port `Payments`, which sends the stars invoice), so it is used here directly.
"""

from __future__ import annotations

import asyncio
import itertools
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import Message
from sqlalchemy import func, select

from shop_bot.db.settings import update_setting
from shop_bot.integrations.payments import PROVIDERS
from shop_bot.integrations.payments.common import Invoice
from shop_bot.port.models import Checkout, CheckoutEvent
from shop_bot.standalone.compose import FLAG_ENV
from sunrise_infrastructure.db import Job, Payment, Setting, Subscription, now

from .installation import no_network

pytestmark = pytest.mark.postgres

PAYER = 777001


def methods_row(*names: str) -> dict:
    """The engine's `payment_methods` row with these methods on."""
    return {
        "version": 1,
        "minimum_subscription_amount": "1.00",
        "methods": [
            {
                "id": name,
                "label": name,
                "provider": name,
                "provider_method": name,
                "discount_percent": "0",
                "enabled": True,
                "currencies": ["RUB"],
                "mapping_contract": "gateway-v1",
            }
            for name in names
        ],
    }


_ids = itertools.count(1)


def panel_down(request: httpx.Request) -> httpx.Response:
    """Remnawave is down the whole time: money is recorded, provisioning waits (no network)."""
    return httpx.Response(503)


@pytest.fixture
def shop(running_installation, monkeypatch):
    runtime = running_installation

    async def stars_invoice(order, **options):
        # The old bot sent the invoice to the chat; its identity names chat and message.
        return Invoice(f"stars-invoice-{PAYER}-{next(_ids)}", None)

    monkeypatch.setattr(PROVIDERS["telegram_stars"], "create_invoice", stars_invoice)
    product = runtime.web.save_plan(
        dict(
            plan_name="Доступ",
            months="1",
            price="100",
            device_limit="2",
            traffic_limit_bytes="0",
            extra_device_price="50",
            internal_squads="11111111-1111-4111-8111-111111111111",
        ),
        str(uuid4()),
    )
    # A shop that sells for stars, as the old bot's owner set it up: the method row, a name.
    update_setting("service_name", "Пример VPN")
    with runtime.db.transaction() as session:
        session.merge(Setting(key="payment_methods", value=methods_row("telegram_stars")))
    account = runtime.commerce.resolve_telegram(PAYER)
    return runtime, account["id"], product


def old_stars_order(runtime, account_id, product, action="purchase", **extra):
    """An order of the old bot: quoted and created by the engine, its stars invoice sent."""
    quote = runtime.commerce.quote(
        account_id, product, 30, action, payment_method="telegram_stars", **extra
    )
    order = runtime.commerce.create_order(account_id, quote["id"], str(uuid4()), source="bot")
    with runtime.db.transaction() as session:
        checkout = session.get(Checkout, order["id"])
        assert checkout.provider == "telegram_stars" and checkout.state == "pending"
        return order["id"], checkout.provider_amount


class Telegram:
    """Answers the core bot's Telegram calls and keeps them."""

    def __init__(self):
        self.calls = []

    async def make_request(self, session, bot, method, timeout=None):
        name = type(method).__name__
        self.calls.append(method)
        if name == "AnswerPreCheckoutQuery":
            return True
        if name in {"SendMessage", "EditMessageText"}:
            return Message.model_validate(
                {
                    "message_id": len(self.calls),
                    "date": 1791384304,
                    "chat": {"id": method.chat_id or PAYER, "type": "private"},
                    "text": method.text,
                },
                context={"bot": bot},
            )
        return await no_network(session, bot, method, timeout)

    def answers(self):
        return [c for c in self.calls if type(c).__name__ == "AnswerPreCheckoutQuery"]


@pytest.fixture
async def core(shop, monkeypatch):
    """The core bot after the switch, on the installation the old bot used."""
    from shop_bot.bot_controller import BotController

    telegram = Telegram()

    async def make_request(session, bot, method, timeout=None):
        return await telegram.make_request(session, bot, method, timeout)

    monkeypatch.setattr(AiohttpSession, "make_request", make_request)
    monkeypatch.setenv(FLAG_ENV, "1")
    controller = BotController()
    controller.set_loop(asyncio.get_running_loop())
    result = await controller.start("shop")
    assert result["status"] == "success", result
    # The start reloads the runtime with a new engine and panel client: the fakes go in after.
    runtime = shop[0]
    runtime.commerce.connection_provider = SimpleNamespace(get=lambda url: [])
    runtime.panel.client.close()
    runtime.panel.client = httpx.Client(
        base_url="https://panel.example/api/", transport=httpx.MockTransport(panel_down)
    )
    try:
        yield controller, telegram
    finally:
        await controller.close()


def _user():
    return {"id": PAYER, "is_bot": False, "first_name": "Покупатель"}


def pre_checkout(payload, amount):
    return {
        "update_id": next(_ids),
        "pre_checkout_query": {
            "id": f"pc-{next(_ids)}",
            "from": _user(),
            "currency": "XTR",
            "total_amount": amount,
            "invoice_payload": payload,
        },
    }


def successful_payment(payload, amount, charge="stars-charge-1"):
    return {
        "update_id": next(_ids),
        "message": {
            "message_id": next(_ids),
            "date": 1791384304,
            "chat": {"id": PAYER, "type": "private"},
            "from": _user(),
            "successful_payment": {
                "currency": "XTR",
                "total_amount": amount,
                "invoice_payload": payload,
                "telegram_payment_charge_id": charge,
                "provider_payment_charge_id": "",
            },
        },
    }


def paid_on_the_old_path(runtime, order_id, stars):
    """The old bot recorded a stars payment through the engine (`accept_stars_payment`)."""
    payment = SimpleNamespace(
        currency="XTR",
        total_amount=stars,
        telegram_payment_charge_id=f"old-charge-{next(_ids)}",
        invoice_payload=order_id,
    )
    runtime.payments.accept_stars_payment(payment, PAYER)
    runtime.payments.fulfill(order_id)
    runtime.commerce.run_jobs()


def subscription_of(runtime):
    with runtime.db.transaction() as session:
        [row] = session.scalars(select(Subscription)).all()
        return row.id, row.expires_at, row.devices_limit


def old_order_of(runtime, account_id, product, kind):
    """A stars order of the old bot of `kind`; renewal and devices onto a subscription it sold."""
    if kind == "purchase":
        return old_stars_order(runtime, account_id, product)
    first, stars = old_stars_order(runtime, account_id, product)
    paid_on_the_old_path(runtime, first, stars)
    sid, _, _ = subscription_of(runtime)
    if kind == "renew":
        return old_stars_order(runtime, account_id, product, "renew", subscription_id=sid)
    return old_stars_order(
        runtime, account_id, product, "devices", subscription_id=sid, extra_devices=1
    )


def facts(runtime):
    """Payments, subscriptions and the subscription's term and devices, once one exists."""
    with runtime.db.transaction() as session:
        payments = session.scalar(select(func.count()).select_from(Payment))
        rows = session.scalars(select(Subscription)).all()
    term = [(row.expires_at, row.devices_limit) for row in rows]
    return payments, len(rows), term


async def due_jobs(runtime, controller):
    """Runs the core jobs now, as the controller's loop would after their delay."""
    with runtime.db.transaction() as session:
        for job in session.scalars(select(Job).where(Job.state.in_(("pending", "scheduled")))):
            job.available_at = min(job.available_at, now())
    await controller.applications["shop"].run_due_jobs()


@pytest.mark.parametrize("kind", ["purchase", "renew", "devices"])
@pytest.mark.parametrize("asked", [True, False], ids=["asked_core", "asked_old_bot"])
async def test_an_old_stars_invoice_paid_after_the_switch_is_recorded_once(shop, core, kind, asked):
    """`asked_old_bot`: the old bot answered `pre_checkout_query`, then the restart; the core
    gets only `successful_payment` and has no `stars_scan` job of its own (design 3.8, 4b)."""
    runtime, account_id, product = shop
    controller, telegram = core
    order_id, stars = await asyncio.to_thread(old_order_of, runtime, account_id, product, kind)
    before = facts(runtime)

    if asked:
        await controller._feed_update("shop", pre_checkout(order_id, stars))
        assert [answer.ok for answer in telegram.answers()] == [True]
    await controller._feed_update("shop", successful_payment(order_id, stars, "charge-a"))
    after = facts(runtime)
    assert after[0] == before[0] + 1
    # Telegram does not repeat after our answer, but a second delivery must change nothing.
    await controller._feed_update("shop", successful_payment(order_id, stars, "charge-a"))
    await due_jobs(runtime, controller)
    assert facts(runtime) == after
    if kind == "purchase":
        assert after[1] == 1
    else:
        [(expires, devices)] = before[2]
        [(new_expires, new_devices)] = after[2]
        if kind == "renew":
            assert (new_expires - expires, new_devices) == (timedelta(days=30), devices)
        else:
            assert (new_expires, new_devices) == (expires, devices + 1)


async def test_a_split_payment_the_core_cannot_record_at_once_is_kept_and_recorded_once(
    shop, core, monkeypatch
):
    """The old bot said ok to `pre_checkout_query`, the restart, then the first try to record
    `successful_payment` fails: the core keeps the fact as a `stars_scan` job (spec 4.5)."""
    from shop_bot.standalone.payments import StandalonePayments

    runtime, account_id, product = shop
    controller, telegram = core
    order_id, stars = await asyncio.to_thread(old_order_of, runtime, account_id, product, "renew")
    before = facts(runtime)

    def down(self, payment_id, fact):
        raise RuntimeError("the database went away")

    with monkeypatch.context() as patch:
        patch.setattr(StandalonePayments, "_settle", down)
        await controller._feed_update("shop", successful_payment(order_id, stars, "charge-b"))
    assert facts(runtime) == before
    with runtime.db.transaction() as session:
        [kept] = session.scalars(select(Job).where(Job.payload["fact"].isnot(None))).all()
        assert (kept.kind, kept.state) == ("stars_scan", "scheduled")

    await due_jobs(runtime, controller)
    after = facts(runtime)
    assert after[0] == before[0] + 1
    [(expires, _)], [(new_expires, _)] = before[2], after[2]
    assert new_expires - expires == timedelta(days=30)
    # The kept job and a late repeat of the update are the same charge: nothing changes.
    await controller._feed_update("shop", successful_payment(order_id, stars, "charge-b"))
    await due_jobs(runtime, controller)
    assert facts(runtime) == after


@pytest.mark.parametrize("provider", ["platega", "cryptobot"])
async def test_an_old_link_checkout_paid_after_the_switch_is_fulfilled_once(shop, core, provider):
    """A payment link the old bot opened is confirmed by the provider's webhook after the
    switch; the webhook and its repeats fulfil the order once."""
    from helpers import signed_payment

    runtime, account_id, product = shop

    def opened():
        async def link(order, **options):
            return Invoice("42", "https://pay.example/42")

        PROVIDERS[provider].create_invoice, saved = link, PROVIDERS[provider].create_invoice
        try:
            with runtime.db.transaction() as session:
                session.merge(Setting(key="payment_methods", value=methods_row(provider)))
            quote = runtime.commerce.quote(
                account_id, product, 30, "purchase", payment_method=provider
            )
            return runtime.commerce.create_order(
                account_id, quote["id"], str(uuid4()), source="bot"
            )
        finally:
            PROVIDERS[provider].create_invoice = saved

    order = await asyncio.to_thread(opened)

    def paid():
        data, raw, auth = signed_payment(provider, order["id"])
        headers = auth if isinstance(auth, dict) else {"crypto-pay-api-signature": auth}
        for _ in range(3):
            runtime.payments.webhook(provider, data, raw, headers)
        runtime.payments.fulfill(order["id"])
        runtime.commerce.run_jobs()

    await asyncio.to_thread(paid)
    await asyncio.to_thread(paid)
    with runtime.db.transaction() as session:
        assert session.get(Checkout, order["id"]).state == "provisioning"
        assert session.scalar(select(func.count()).select_from(CheckoutEvent)) == 1
        assert session.scalar(select(func.count()).where(Job.kind == "provision")) == 1
    assert facts(runtime)[:2] == (1, 1)


# R1 (design 3.8, 4e): a link payment's notice comes from the runtime's background groups


def _sent(delivered, text):
    return [payload for _, payload, _ in delivered if text in str(payload)]


async def test_a_link_payment_webhook_gives_one_paid_notice_through_the_runtime_groups(shop, core):
    """The provider's webhook only records the payment (`Payments.webhook` → `apply`); the
    runtime's "payments" group fulfils it and the "notifications" group delivers the engine's
    «Заказ оплачен» once. Repeats of the webhook and of both ticks add nothing (design 3.8, R1:
    the old bot's notice survives the switch only through these groups)."""
    from helpers import signed_payment

    from shop_bot.services.settings import initialize_credentials
    from shop_bot.web.app import create_webhook_app

    runtime, account_id, product = shop
    controller, _ = core
    groups = runtime.groups()
    assert runtime.payments.recover in groups["payments"]
    assert runtime.notifications.deliver_pending in groups["notifications"]

    def opened():
        async def link(order, **options):
            return Invoice("42", "https://pay.example/42")

        PROVIDERS["cryptobot"].create_invoice, saved = link, PROVIDERS["cryptobot"].create_invoice
        try:
            with runtime.db.transaction() as session:
                session.merge(Setting(key="payment_methods", value=methods_row("cryptobot")))
            quote = runtime.commerce.quote(
                account_id, product, 30, "purchase", payment_method="cryptobot"
            )
            return runtime.commerce.create_order(
                account_id, quote["id"], str(uuid4()), source="bot"
            )
        finally:
            PROVIDERS["cryptobot"].create_invoice = saved

    order = await asyncio.to_thread(opened)
    # The runtime's `NotificationService` sends by the Bot API over httpx: kept here instead.
    delivered = []
    runtime.notifications.telegram_transport = lambda *args: delivered.append(args)
    await asyncio.to_thread(initialize_credentials)
    app = create_webhook_app(controller)
    app.config.update(TESTING=True)
    client = app.test_client()
    data, raw, signature = signed_payment("cryptobot", order["id"])

    def webhook():
        response = client.post(
            "/cryptobot-webhook",
            data=raw,
            headers={"crypto-pay-api-signature": signature, "Content-Type": "application/json"},
        )
        assert response.status_code == 200, response.text

    await asyncio.to_thread(webhook)
    assert _sent(delivered, "Заказ оплачен") == [], "the webhook alone notifies nobody"
    for _ in range(2):
        await asyncio.to_thread(runtime.tick, "payments")
        await asyncio.to_thread(runtime.tick, "notifications")
        assert len(_sent(delivered, "Заказ оплачен")) == 1
        await asyncio.to_thread(webhook)
    with runtime.db.transaction() as session:
        assert session.get(Checkout, order["id"]).state == "provisioning"
    assert facts(runtime)[:2] == (1, 1)


# L1 (design 3.8): the group table is built per tick from the current runtime


def _runtime(commerce, payments, notifications=None):
    from shop_bot.port.lifecycle import Lifecycle
    from shop_bot.port.runtime import Runtime

    rt = Runtime.__new__(Runtime)
    rt.lock, rt.settings, rt.db, rt.instance_id = Lifecycle(), None, None, "example"
    rt.commerce, rt.payments = commerce, payments
    rt.notifications = notifications or SimpleNamespace(deliver_pending=lambda: None)
    rt.events = SimpleNamespace(reconcile_pending=lambda limit: None)
    rt.refresh_mappings = lambda: None
    return rt


def _commerce(calls, name):
    return SimpleNamespace(
        run_jobs=lambda: calls.append(f"{name}.run_jobs"),
        retention=SimpleNamespace(
            schedule_due=lambda: calls.append(f"{name}.schedule_due"),
            run_jobs=lambda: calls.append(f"{name}.retention"),
        ),
    )


def test_a_reload_between_ticks_is_used_by_the_next_tick(monkeypatch):
    from sunrise_infrastructure import broadcasts, scheduler

    class Quiet:
        def __init__(self, *args):
            pass

        def __getattr__(self, name):
            return lambda *a, **k: None

    monkeypatch.setattr(scheduler, "Scheduler", Quiet)
    monkeypatch.setattr(broadcasts, "BroadcastService", Quiet)
    calls = []
    rt = _runtime(
        _commerce(calls, "old"), SimpleNamespace(recover=lambda: calls.append("old.recover"))
    )
    rt.tick("payments")
    rt.tick("retention")
    # What `Runtime.reload` swaps under the write lock.
    rt.commerce = _commerce(calls, "new")
    rt.payments = SimpleNamespace(recover=lambda: calls.append("new.recover"))
    rt.tick("payments")
    rt.tick("retention")
    assert calls == [
        "old.recover",
        "old.schedule_due",
        "old.retention",
        "new.recover",
        "new.schedule_due",
        "new.retention",
    ]


def test_a_tick_without_commerce_does_nothing():
    rt = _runtime(None, SimpleNamespace(recover=lambda: pytest.fail("ran without commerce")))
    for name, _ in rt.WORK_GROUPS:
        rt.tick(name)


def test_work_runs_exactly_the_groups_of_the_table(monkeypatch):
    from sunrise_infrastructure import broadcasts, scheduler

    class Quiet:
        def __init__(self, *args):
            pass

        def __getattr__(self, name):
            return lambda *a, **k: None

    monkeypatch.setattr(scheduler, "Scheduler", Quiet)
    monkeypatch.setattr(broadcasts, "BroadcastService", Quiet)
    rt = _runtime(_commerce([], "c"), SimpleNamespace(recover=lambda: None))
    assert [name for name, _ in rt.WORK_GROUPS] == list(rt.groups())
