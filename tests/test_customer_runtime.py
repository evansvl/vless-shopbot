"""Exercise the actual customer dispatcher, shared website catalog and durable payments."""

import json
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import fakeredis
import fakeredis.aioredis
import httpx
import pytest
from aiogram import Bot
from helpers import migration_head, signed_payment
from port_reference.test_dispatcher import callback_update, find_button, message_update
from port_reference.test_presentation import TOKEN, FakeSession
from sqlalchemy import func, select, text
from test_port_postgres import postgres as postgres

from shop_bot.core.config import get_settings
from shop_bot.db.settings import update_setting
from shop_bot.integrations.payments import CHECKOUT_PROVIDERS, PROVIDERS, WEBHOOK_PROVIDERS
from shop_bot.integrations.payments.common import Invoice, PaymentError
from shop_bot.port.context import install
from shop_bot.port.models import Checkout, CheckoutEvent
from shop_bot.port.runtime import Runtime
from shop_bot.port.settings import website_settings
from sunrise_infrastructure.db import (
    Account,
    Job,
    Notification,
    Payment,
    Segment,
    Setting,
    StaffRole,
    Subscription,
)

# Heleket only confirms invoices opened before 3.0.0, by webhook.
PAYMENT_PROVIDERS = list(CHECKOUT_PROVIDERS) + [
    name for name in WEBHOOK_PROVIDERS if name not in CHECKOUT_PROVIDERS
]


def configure(monkeypatch):
    monkeypatch.setenv("APPLICATION_URL", "https://shop.example")
    get_settings.cache_clear()
    for key, value in dict(
        telegram_bot_token=TOKEN,
        telegram_bot_username="test_shop_bot",
        admin_telegram_id="101",
        remnawave_base_url="https://panel.example",
        remnawave_api_token="test-panel-secret",
        force_subscription="false",
    ).items():
        update_setting(key, value)


def test_website_configuration_builds_real_production_settings_without_test_admission(monkeypatch):
    from sqlalchemy.engine import make_url

    configure(monkeypatch)
    stores = SimpleNamespace(
        postgres_url=lambda: make_url("postgresql+psycopg://shopbot:test@db/shopbot"),
        redis_url=lambda: "redis://localhost/0",
    )
    settings = website_settings(str(uuid4()), stores)
    assert settings.runtime_mode == "production" and settings.local_test is False
    assert settings.owner_id == "101" and settings.bot_token == TOKEN
    assert not settings.production_admission_file
    assert settings.instance.telegram_bot_username == "test_shop_bot"
    assert TOKEN not in repr(settings)


def fake_redis(monkeypatch):
    server = fakeredis.FakeServer()
    monkeypatch.setattr(
        "shop_bot.port.runtime.Redis.from_url", lambda *a, **k: fakeredis.FakeRedis(server=server)
    )
    monkeypatch.setattr(
        "shop_bot.port.runtime.AsyncRedis.from_url",
        lambda *a, **k: fakeredis.aioredis.FakeRedis(server=server),
    )


def test_runtime_migrates_an_empty_database_at_startup(postgres, monkeypatch, payment_credentials):
    """The other runtime tests start from a migrated copy, so this one keeps the startup upgrade."""
    configure(monkeypatch)
    fake_redis(monkeypatch)
    stores = SimpleNamespace(
        postgres_url=lambda: postgres.url, redis_url=lambda: "redis://localhost/0"
    )
    runtime = Runtime(stores)
    try:
        with postgres.connect() as connection:
            version = connection.scalar(text("SELECT version_num FROM v5_alembic_version"))
        assert version == migration_head()
    finally:
        runtime.close()


@pytest.fixture
def customer_runtime(migrated_postgres, monkeypatch, payment_credentials):
    configure(monkeypatch)
    fake_redis(monkeypatch)
    stores = SimpleNamespace(
        postgres_url=lambda: migrated_postgres.url, redis_url=lambda: "redis://localhost/0"
    )
    runtime = Runtime(stores)
    runtime.commerce.connection_provider = SimpleNamespace(get=lambda url: [])
    install(runtime)
    try:
        yield runtime
    finally:
        install(None)
        runtime.close()


def plan(runtime, key=None):
    return runtime.web.save_plan(
        dict(
            plan_name="Доступ",
            months="1",
            price="100",
            device_limit="2",
            traffic_limit_bytes="0",
            internal_squads="11111111-1111-4111-8111-111111111111",
        ),
        key or str(uuid4()),
    )


def test_catalog_is_shared_and_repeated_website_save_creates_one_product(customer_runtime):
    runtime = customer_runtime
    key = str(uuid4())
    first = plan(runtime, key)
    assert plan(runtime, key) == first
    products = runtime.commerce.catalog()["products"]
    assert len(products) == 1 and products[0]["id"] == first
    assert runtime.web.plans()[0]["price"] == Decimal("100")
    runtime.console.bot_product_save(
        runtime.web.actor(), first, {"price": "199.00"}, "Проверка общего каталога", confirmed=True
    )
    assert runtime.web.plans()[0]["price"] == Decimal("199")


def test_owner_alert_dispatcher_authorizes_only_the_configured_owner(customer_runtime):
    runtime = customer_runtime
    account = runtime.commerce.resolve_telegram(101)

    assert runtime.console.pending_owner_alerts(account["id"], limit=1) == {"items": []}
    assert runtime.console.telegram_recipient_allowlist == frozenset({"101"})


def test_notification_delivery_audience_is_still_role_scoped(customer_runtime):
    runtime = customer_runtime
    runtime.commerce.resolve_telegram(101)
    runtime.commerce.resolve_telegram(102)
    with runtime.db.transaction() as session:
        owner = session.scalar(select(Account).where(Account.telegram_id == 101))
        customer = session.scalar(select(Account).where(Account.telegram_id == 102))
        session.add(StaffRole(account_id=owner.id, role="owner"))
        session.flush()
        assert runtime.notifications._audiences_in(session, owner) == {"account", "staff", "owner"}
        assert runtime.notifications._audiences_in(session, customer) == {"account"}


def test_theme_seed_adds_promo_and_faq_icons_without_overwriting_custom_values(customer_runtime):
    runtime = customer_runtime
    with runtime.db.transaction() as session:
        theme = session.get(Setting, "telegram_theme")
        theme.value = {"styles": {"promo": "success"}, "icons": {"promo": {"fallback": "custom"}}}
    runtime._initialize_theme()
    with runtime.db.transaction() as session:
        theme = session.get(Setting, "telegram_theme").value
    from shop_bot.bot.appearance import ICONS

    assert theme["icons"]["promo"] == {"fallback": "custom"}
    assert theme["icons"]["help"]["custom_emoji_id"] == ICONS["help"]
    assert theme["styles"] == {"promo": "success"}


async def test_real_main_and_admin_menus_use_shared_services(customer_runtime):
    runtime, session = customer_runtime, FakeSession()
    application = runtime.application_for(Bot(TOKEN, session=session))
    try:
        await application.dispatcher.feed_update(application.bot, message_update())
        menu = next(call for call in reversed(session.calls) if getattr(call, "reply_markup", None))
        labels = [button.text for row in menu.reply_markup.inline_keyboard for button in row]
        for expected in (
            "Каталог",
            "Подписки",
            "Профиль",
            "Бонусы",
            "Промокод",
            "FAQ",
            "Админ-панель",
        ):
            assert any(expected in text for text in labels), labels
        assert not any(
            label in text
            for text in labels
            for label in ("История платежей", "Уведомления", "Новости серверов")
        ), labels
        from shop_bot.bot.appearance import ICONS

        assert (
            next(
                button
                for row in menu.reply_markup.inline_keyboard
                for button in row
                if button.text == "Промокод"
            ).icon_custom_emoji_id
            == ICONS["bonus"]
        )
        assert (
            next(
                button
                for row in menu.reply_markup.inline_keyboard
                for button in row
                if button.text == "FAQ"
            ).icon_custom_emoji_id
            == ICONS["help"]
        )
        assert any(
            button.icon_custom_emoji_id
            for row in menu.reply_markup.inline_keyboard
            for button in row
        )
        await application.dispatcher.feed_update(
            application.bot, callback_update(find_button(session, "Админ-панель"))
        )
        assert find_button(session, "Товары")
        assert find_button(session, "Статистика")
        # Restart from persistent conversations; the same admin callback remains usable.
        token = find_button(session, "Товары")
        second = runtime.application_for(Bot(TOKEN, session=session))
        try:
            await second.dispatcher.feed_update(second.bot, callback_update(token))
            assert any(
                "товар" in (getattr(call, "text", "") or "").lower() for call in session.calls
            )
        finally:
            await second.conversations.redis.aclose()
            await second.bot.session.close()
    finally:
        await application.conversations.redis.aclose()
        await application.bot.session.close()


class Panel:
    def __init__(self):
        self.users = {}
        self.creates = 0
        self.lose_response = False

    def handle(self, request):
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if request.method == "GET":
            if "/by-username/" in path:
                user = next(
                    (u for u in self.users.values() if u["username"] == path.rsplit("/", 1)[1]),
                    None,
                )
            elif "/by-short-uuid/" in path:
                user = next(
                    (u for u in self.users.values() if u["shortUuid"] == path.rsplit("/", 1)[1]),
                    None,
                )
            else:
                user = self.users.get(int(path.rsplit("/", 1)[1]))
            return httpx.Response(200, json={"response": user}) if user else httpx.Response(404)
        if request.method == "POST":
            self.creates += 1
            identifier = len(self.users) + 1
            user = dict(
                body,
                id=identifier,
                subscriptionUrl="https://panel.example/sub/" + body["shortUuid"],
                userTraffic={
                    "usedTrafficBytes": 0,
                    "lifetimeUsedTrafficBytes": 0,
                    "firstConnectedAt": None,
                    "onlineAt": None,
                },
                createdAt="2026-10-01T00:00:00Z",
                description=None,
                tag=None,
                externalSquadUuid=None,
            )
            self.users[identifier] = user
        else:
            identifier = body["id"]
            self.users[identifier].update(body)
            user = self.users[identifier]
        user["activeInternalSquads"] = [
            {"uuid": value, "name": "Test"} if isinstance(value, str) else value
            for value in user["activeInternalSquads"]
        ]
        if self.lose_response:
            self.lose_response = False
            raise httpx.ReadTimeout("lost response")
        return httpx.Response(200, json={"response": user})


def checkout(runtime, provider, monkeypatch):
    product_id = plan(runtime)
    account = runtime.commerce.resolve_telegram(101)

    async def create(order, **options):
        if provider == "telegram_stars":
            # The bot sends the invoice to the chat; its identity names chat and message.
            return Invoice("stars-invoice-101-7", None)
        return Invoice("42", "https://pay.example/42")

    monkeypatch.setattr(PROVIDERS[provider], "create_invoice", create)
    if provider in CHECKOUT_PROVIDERS:
        quote = runtime.commerce.quote(
            account["id"], product_id, 30, "purchase", payment_method=provider
        )
        return runtime.commerce.create_order(account["id"], quote["id"], str(uuid4()))
    # Heleket opens no new invoices: this is one opened before 3.0.0 and still pending.
    quote = runtime.commerce.quote(
        account["id"], product_id, 30, "purchase", payment_method="cryptobot"
    )
    with monkeypatch.context() as patch:
        patch.setattr(runtime.payments, "create", lambda identifier: None)
        order = runtime.commerce.create_order(account["id"], quote["id"], str(uuid4()))
    with runtime.db.transaction() as session:
        saved = session.get(Checkout, order["id"])
        saved.provider, saved.context = provider, runtime.payments.context(provider)
        saved.external_id, saved.url = "42", "https://pay.example/42"
        saved.state = "pending"
    return order


def webhook(runtime, provider, identifier, **changes):
    if provider == "telegram_stars":
        # Stars arrive as a successful_payment update, not as a webhook.
        with runtime.db.transaction() as session:
            stars = session.get(Checkout, identifier).provider_amount
        payment = SimpleNamespace(
            currency=changes.get("currency", "XTR"),
            total_amount=changes.get("amount", stars),
            telegram_payment_charge_id="stars-charge-42",
            invoice_payload=identifier,
        )
        runtime.payments.accept_stars_payment(payment, changes.get("payer", 101))
        return
    data, raw, auth = signed_payment(provider, identifier, **changes)
    headers = auth if isinstance(auth, dict) else {"crypto-pay-api-signature": auth}
    runtime.payments.webhook(provider, data, raw, headers)


@pytest.mark.parametrize("provider", PAYMENT_PROVIDERS)
def test_actual_paid_fulfillment_and_duplicate_webhooks(customer_runtime, monkeypatch, provider):
    runtime, remote = customer_runtime, Panel()
    runtime.panel.client.close()
    runtime.panel.client = httpx.Client(
        base_url="https://panel.example/api/", transport=httpx.MockTransport(remote.handle)
    )
    order = checkout(runtime, provider, monkeypatch)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: webhook(runtime, provider, order["id"]), range(8)))
    runtime.payments.fulfill(order["id"])
    runtime.commerce.run_jobs()
    runtime.payments.fulfill(order["id"])
    with runtime.db.transaction() as session:
        assert session.get(Checkout, order["id"]).state == "fulfilled"
        assert session.scalar(select(func.count()).select_from(Payment)) == 1
        assert session.scalar(select(func.count()).select_from(Subscription)) == 1
        assert session.scalar(select(func.count()).select_from(Segment)) == 1
        count = session.scalar(select(func.count()).select_from(Notification))
    webhook(runtime, provider, order["id"])
    runtime.payments.fulfill(order["id"])
    with runtime.db.transaction() as session:
        assert session.scalar(select(func.count()).select_from(Notification)) == count
        assert session.scalar(select(func.count()).select_from(CheckoutEvent)) == 1
    assert remote.creates == 1


def test_trial_repeats_and_races_use_one_durable_entitlement(customer_runtime):
    runtime = customer_runtime
    remote = Panel()
    runtime.panel.client.close()
    runtime.panel.client = httpx.Client(
        base_url="https://panel.example/api/", transport=httpx.MockTransport(remote.handle)
    )
    plan(runtime)
    account = runtime.commerce.resolve_telegram(102)
    with ThreadPoolExecutor(max_workers=4) as pool:
        result = list(pool.map(lambda _: runtime.commerce.trial(account["id"]), range(4)))
    assert len({row["subscription_id"] for row in result}) == 1
    runtime.commerce.run_jobs()
    with runtime.db.transaction() as session:
        assert session.scalar(select(func.count()).select_from(Subscription)) == 1
        assert session.scalar(select(func.count()).select_from(Segment)) == 1
        job = session.scalar(select(Job).where(Job.kind == "provision"))
        assert job.state == "done", job.last_error
    assert remote.creates == 1


@pytest.mark.parametrize("provider", PAYMENT_PROVIDERS)
def test_wrong_amount_or_currency_cannot_confirm(customer_runtime, monkeypatch, provider):
    order = checkout(customer_runtime, provider, monkeypatch)
    mismatches = (
        ({"amount": 1}, {"currency": "USD"}, {"payer": 102})
        if provider == "telegram_stars"
        else ({"amount": "0.01"}, {"currency": "USD"}, {"provider_id": "unknown"})
    )
    for changes in mismatches:
        with pytest.raises(PaymentError):
            webhook(customer_runtime, provider, order["id"], **changes)
    with customer_runtime.db.transaction() as session:
        assert session.get(Checkout, order["id"]).state == "pending"
        assert session.scalar(select(func.count()).select_from(Payment)) == 0


def test_order_and_checkout_commit_together_before_transport(customer_runtime, monkeypatch):
    runtime = customer_runtime
    product = plan(runtime)
    account = runtime.commerce.resolve_telegram(101)
    quote = runtime.commerce.quote(
        account["id"], product, 30, "purchase", payment_method="cryptobot"
    )

    def interrupted(identifier):
        raise RuntimeError("process interrupted before invoice transport")

    monkeypatch.setattr(runtime.payments, "create", interrupted)
    with pytest.raises(RuntimeError):
        runtime.commerce.create_order(account["id"], quote["id"], str(uuid4()))
    from sunrise_infrastructure.db import Order

    with runtime.db.transaction() as session:
        order = session.scalar(select(Order))
        saved = session.get(Checkout, order.id)
        assert saved.state == "prepared" and saved.amount_minor == 10000


@pytest.mark.parametrize("provider", PAYMENT_PROVIDERS)
def test_lost_panel_response_recovery_does_not_duplicate_access(
    customer_runtime, monkeypatch, provider
):
    runtime, remote = customer_runtime, Panel()
    runtime.panel.client.close()
    runtime.panel.client = httpx.Client(
        base_url="https://panel.example/api/", transport=httpx.MockTransport(remote.handle)
    )
    order = checkout(runtime, provider, monkeypatch)
    webhook(runtime, provider, order["id"])
    runtime.payments.fulfill(order["id"])
    remote.lose_response = True
    runtime.commerce.run_jobs()
    from sunrise_infrastructure.db import now

    with runtime.db.transaction() as session:
        job = session.scalar(select(Job).where(Job.kind == "provision"))
        job.available_at = now()
    runtime.commerce.run_jobs()
    runtime.payments.fulfill(order["id"])
    with runtime.db.transaction() as session:
        assert session.get(Checkout, order["id"]).state == "fulfilled"
        assert session.scalar(select(func.count()).select_from(Segment)) == 1
    assert remote.creates == 1


def test_configuration_survives_reconfigure_and_preserves_secret(customer_runtime):
    runtime = customer_runtime
    runtime.configuration.update(
        {
            "service_name": "Updated service",
            "enable_referrals": "false",
            "referral_percentage": "17",
        }
    )
    assert runtime.configuration.get("referral_percentage") == "17"
    runtime.configure()
    assert runtime.settings.app_name == "Updated service"
    original = runtime.panel
    runtime.configuration.update({"admin_telegram_id": "not-an-id"})
    with pytest.raises(ValueError):
        runtime.configure()
    assert runtime.panel is original and runtime.commerce
    runtime.configuration.update({"admin_telegram_id": "102"})
    assert runtime.settings.current_admin_ids() == ("102",)


def test_existing_web_pages_use_shared_commerce(customer_runtime):
    from test_web import login

    from shop_bot.bot_controller import BotController
    from shop_bot.services.settings import initialize_credentials
    from shop_bot.web.app import create_webhook_app

    runtime = customer_runtime
    initialize_credentials()
    plan(runtime)
    app = create_webhook_app(BotController())
    app.config.update(TESTING=True)
    client = app.test_client()
    assert login(client).status_code == 302
    for path in (
        "/dashboard",
        "/settings",
        "/users",
        "/admin",
        "/tariffs",
        "/broadcasts",
    ):
        response = client.get(path)
        assert response.status_code == 200, (path, response.status_code)
    assert client.get("/healthz").json == {"status": "ok"}
    assert client.get("/notifications").status_code == 404


def test_ambiguous_notification_claim_is_quarantined_after_restart(customer_runtime):
    from datetime import timedelta

    from sunrise_infrastructure.db import NotificationDelivery, now

    runtime = customer_runtime
    account = runtime.commerce.resolve_telegram(101)
    with runtime.db.transaction() as session:
        runtime.notifications.emit_in(
            session,
            account["id"],
            "restart-check",
            "payment_received",
            "Заказ оплачен",
            "Проверка очереди",
            channel="telegram",
        )
        session.flush()
        delivery = session.scalar(select(NotificationDelivery))
        delivery.state = "in_flight"
        delivery.available_at = now() - timedelta(minutes=1)
    runtime.notifications._recover_claims()
    with runtime.db.transaction() as session:
        delivery = session.scalar(select(NotificationDelivery))
        assert delivery.state == "review" and delivery.last_error == "delivery_outcome_unknown"


def test_panel_mapping_keeps_paid_snapshot_after_tariff_edit(customer_runtime, monkeypatch):
    from sunrise_infrastructure.db import Product

    runtime = customer_runtime
    checkout(runtime, "cryptobot", monkeypatch)
    old = "11111111-1111-4111-8111-111111111111"
    with runtime.db.transaction() as session:
        session.scalar(select(Product)).internal_squad_uuid = "22222222-2222-4222-8222-222222222222"
    runtime.refresh_mappings()
    assert old in runtime.panel.squads


def test_preflight_refuses_legacy_commerce_without_changing_source(tmp_path):
    import sqlite3

    from shop_bot.port.preflight import check

    source = tmp_path / "legacy.db"
    with sqlite3.connect(source) as connection:
        connection.executescript("CREATE TABLE plans(id INTEGER); INSERT INTO plans VALUES(1);")
    before = source.read_bytes()
    with pytest.raises(ValueError, match="reviewed import"):
        check(source)
    assert source.read_bytes() == before


def test_corrupt_site_field_can_be_repaired_without_losing_other_settings(customer_runtime):
    from sunrise_infrastructure.db import Setting

    runtime = customer_runtime
    with runtime.db.transaction() as session:
        session.get(Setting, "site:telegram_bot_token").value = {"broken": True}
    assert runtime.configuration.get("telegram_bot_token") is None
    runtime.configuration.update({"telegram_bot_token": TOKEN})
    assert runtime.configuration.get("telegram_bot_token") == TOKEN
    assert runtime.configuration.get("admin_telegram_id") == "101"


async def test_support_summary_reads_shared_subscription(customer_runtime):
    from datetime import timedelta

    from shop_bot.bot.support_handlers import get_user_summary
    from sunrise_infrastructure.db import Subscription, now

    runtime = customer_runtime
    product_id = plan(runtime)
    account = runtime.commerce.resolve_telegram(101)
    with runtime.db.transaction() as session:
        session.add(
            Subscription(
                account_id=account["id"],
                product_id=product_id,
                name="Моя подписка",
                status="active",
                expires_at=now() + timedelta(days=30),
                environment="live",
            )
        )
    summary = await get_user_summary(101, "support_user")
    assert "Доступ" in summary and "перенос требуется" in summary


def test_site_roundtrip_keeps_non_monthly_tariff_terms(customer_runtime):
    runtime = customer_runtime
    identifier = plan(runtime)
    runtime.console.bot_product_save(
        runtime.web.actor(),
        identifier,
        {"base_period_days": 7, "periods": [{"days": 7, "months": 1, "discount_percent": "0"}]},
        "Проверка срока",
        confirmed=True,
    )
    value = runtime.web.get_plan(identifier)
    runtime.web.save_plan(
        dict(
            plan_id=identifier,
            plan_name=value["plan_name"],
            months=str(value["months"]),
            base_period_days=str(value["base_period_days"]),
            price=str(value["price"]),
            device_limit=str(value["device_limit"]),
            traffic_limit_bytes="0",
            internal_squads=",".join(json.loads(value["internal_squads"])),
            periods_text=value["periods_text"],
        ),
        str(uuid4()),
    )
    assert runtime.web.get_plan(identifier)["base_period_days"] == 7
