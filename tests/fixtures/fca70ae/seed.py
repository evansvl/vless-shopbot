"""Fill an empty database through the services of commit fca70ae (runs inside its image).

build_dump.py starts this script in a container built from the fca70ae worktree, next to a
disposable PostgreSQL and Redis. Every value is synthetic; secrets come from the environment,
are random per build and are never written to the database. The last stdout line is the
manifest: row counts per table and the key values the upgrade test compares.
"""

import hashlib
import hmac
import json
import os
from types import SimpleNamespace

import httpx
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from shop_bot.db.migrations import initialize_db
from shop_bot.db.repositories import ban_user, register_user_if_not_exists, set_referral_balance
from shop_bot.db.session import connect
from shop_bot.db.settings import update_settings
from shop_bot.integrations.payments import CHECKOUT_PROVIDERS, PROVIDERS, heleket
from shop_bot.integrations.payments.common import Invoice
from shop_bot.port.context import install
from shop_bot.port.runtime import Runtime

OWNER = 100000001
SQUAD_BASIC = "5e6f0a1c-0000-4000-8000-000000000001"
SQUAD_FAMILY = "5e6f0a1c-0000-4000-8000-000000000002"
# Telegram id → role in the fixture.
USERS = {
    OWNER: "example_owner",
    100000002: "example_referrer",
    100000003: "example_trial",
    100000004: "example_paid_platega",
    100000005: "example_paid_cryptobot",
    100000006: "example_paid_heleket",
    100000007: "example_pending_platega",
    100000008: "example_pending_cryptobot",
    100000009: "example_pending_heleket",
    100000010: "example_banned",
    100000011: "example_old_trial",
}
SITE = {
    "service_name": "Example VPN",
    "telegram_bot_username": "example_vpn_bot",
    "admin_telegram_id": str(OWNER),
    "remnawave_base_url": "https://panel.example.com",
    "remnawave_subscription_hosts": "sub.example.com",
    "support_user": "https://t.me/example_vpn_support",
    "support_text": "Пишите в поддержку Example VPN, ответим в течение дня.",
    "about_text": "Example VPN: синтетический магазин для теста обновления.",
    "channel_url": "https://t.me/example_vpn_news",
    "force_subscription": "false",
    "trial_enabled": "true",
    "trial_duration_days": "3",
    "enable_referrals": "true",
    "referral_percentage": "10",
    "referral_discount": "5",
    "discount_cap": "50",
    "bonus_cap": "30",
    "telegram_custom_emoji": "false",
    "platega_merchant_id": "0c0ffee0-0000-4000-8000-000000000001",
    "heleket_merchant_id": "0c0ffee0-0000-4000-8000-000000000002",
    "cryptobot_environment": "testnet",
    "android_url": "https://example.com/apps/android",
    "ios_url": "https://example.com/apps/ios",
}


class Panel:
    """Remnawave stand-in: answers the calls of the fca70ae panel client with fake users."""

    def __init__(self):
        self.users = {}

    def handle(self, request):
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        if request.method == "GET":
            tail = path.rsplit("/", 1)[1]
            if "/by-username/" in path:
                user = next((u for u in self.users.values() if u["username"] == tail), None)
            elif "/by-short-uuid/" in path:
                user = next((u for u in self.users.values() if u["shortUuid"] == tail), None)
            else:
                user = self.users.get(int(tail)) if tail.isdecimal() else None
            return httpx.Response(200, json={"response": user}) if user else httpx.Response(404)
        if request.method == "POST":
            identifier = len(self.users) + 1
            user = dict(
                body,
                id=identifier,
                subscriptionUrl="https://sub.example.com/" + body["shortUuid"],
                userTraffic={
                    "usedTrafficBytes": 0,
                    "lifetimeUsedTrafficBytes": 0,
                    "firstConnectedAt": None,
                    "onlineAt": None,
                },
                createdAt="2026-11-30T00:00:00Z",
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
            {"uuid": value, "name": "Example"} if isinstance(value, str) else value
            for value in user["activeInternalSquads"]
        ]
        return httpx.Response(200, json={"response": user})


def signed(provider, order_id, invoice_id, amount):
    """A provider webhook signed with this build's random credentials."""
    if provider == "platega":
        data = dict(
            id=invoice_id, payload=order_id, amount=amount, currency="RUB", status="CONFIRMED"
        )
        headers = {
            "X-MerchantId": SITE["platega_merchant_id"],
            "X-Secret": os.environ["PLATEGA_SECRET"],
        }
        return data, json.dumps(data).encode(), headers
    if provider == "cryptobot":
        data = dict(
            update_type="invoice_paid",
            payload=dict(
                payload=order_id,
                invoice_id=invoice_id,
                status="paid",
                currency_type="fiat",
                fiat="RUB",
                amount=amount,
            ),
        )
        raw = json.dumps(data).encode()
        key = hashlib.sha256(os.environ["CRYPTOBOT_TOKEN"].encode()).digest()
        signature = hmac.new(key, raw, hashlib.sha256).hexdigest()
        return data, raw, {"crypto-pay-api-signature": signature}
    data = dict(
        order_id=order_id,
        type="payment",
        uuid=invoice_id,
        status="paid",
        currency="RUB",
        amount=amount,
        additional_data="Example VPN",
    )
    data["sign"] = heleket.sign(heleket.serialize(data), os.environ["HELEKET_API_KEY"])
    return data, heleket.serialize(data).encode(), {}


def legacy_users():
    """The previous single-file application's users, imported once by the first start."""
    initialize_db()
    for telegram_id, username in USERS.items():
        referrer = 100000002 if telegram_id in (100000005, 100000008) else None
        register_user_if_not_exists(telegram_id, username, referrer)
    set_referral_balance(100000002, "150.00")
    ban_user(100000010)
    with connect() as conn:
        conn.execute("UPDATE users SET trial_used=1 WHERE telegram_id=?", (100000011,))
    update_settings(SITE)


def account(runtime, telegram_id):
    return runtime.commerce.resolve_telegram(telegram_id)["id"]


def order(runtime, telegram_id, product_id, days, provider):
    invoice_id = provider + "-" + str(telegram_id)

    async def create(wire):
        return Invoice(invoice_id, "https://pay.example.com/" + provider + "/" + invoice_id)

    PROVIDERS[provider].create_invoice = create
    customer = account(runtime, telegram_id)
    quote = runtime.commerce.quote(customer, product_id, days, "purchase", payment_method=provider)
    created = runtime.commerce.create_order(customer, quote["id"], "fixture-" + invoice_id)
    return created, invoice_id


def pay(runtime, provider, created, invoice_id):
    data, raw, headers = signed(provider, created["id"], invoice_id, created["total"])
    runtime.payments.webhook(provider, data, raw, headers)
    runtime.payments.fulfill(created["id"])
    runtime.commerce.run_jobs()
    runtime.payments.fulfill(created["id"])


# Key values per table: primary key plus the columns an upgrade must keep exactly.
KEYS = {
    "v5_alembic_version": ("version_num", ["version_num"]),
    "v5_settings": ("key", ["value"]),
    "v5_accounts": (
        "id",
        [
            "telegram_id",
            "telegram_username",
            "bonus_balance",
            "referrer_id",
            "credit_balance",
            "credit_reserved",
            "credit_currency",
            "credit_provenance",
        ],
    ),
    "v5_credit_ledger": ("operation", ["account_id", "amount", "currency", "provenance"]),
    "v5_products": (
        "id",
        [
            "code",
            "name",
            "price",
            "currency",
            "included_devices",
            "internal_squad_uuid",
            "available",
        ],
    ),
    "v5_subscriptions": (
        "id",
        [
            "account_id",
            "product_id",
            "status",
            "expires_at",
            "devices_limit",
            "panel_uuid",
            "panel_user_id",
            "short_uuid",
            "connection_url",
            "environment",
        ],
    ),
    "v5_segments": ("id", ["subscription_id", "product_id", "starts_at", "ends_at", "paid_value"]),
    "v5_orders": ("id", ["account_id", "status", "amount", "currency"]),
    "v5_payments": ("id", ["order_id", "provider", "provider_id", "amount", "currency"]),
    "shop_checkouts": (
        "id",
        ["provider", "state", "amount_minor", "currency", "external_id", "url", "review"],
    ),
    "v5_security_blocks": ("id", ["context", "rule", "ends_at", "revoked_at"]),
}


def manifest(url, subscription_id, account_id):
    """Counts and key values, rendered by PostgreSQL itself so any client compares them alike."""
    engine = create_engine(make_url(url), hide_parameters=True)
    try:
        with engine.connect() as connection:
            connection.execute(text("SET TIME ZONE 'UTC'"))
            tables = connection.scalars(
                text(
                    "SELECT tablename FROM pg_tables WHERE schemaname = current_schema() "
                    "ORDER BY tablename"
                )
            ).all()
            counts = {
                name: connection.scalar(text(f'SELECT count(*) FROM "{name}"')) for name in tables
            }
            values = {}
            for table, (key, columns) in KEYS.items():
                selected = ", ".join(f'"{column}"::text' for column in [key, *columns])
                rows = connection.execute(text(f'SELECT {selected} FROM "{table}" ORDER BY 1'))
                values[table] = {
                    "key": key,
                    "columns": columns,
                    "rows": {row[0]: list(row[1:]) for row in rows},
                }
    finally:
        engine.dispose()
    return {
        "source_commit": "fca70ae",
        "revision": "shop_0023",
        "counts": counts,
        "values": values,
        "dashboard": {"account_id": account_id, "subscription_id": subscription_id},
        "site": {
            key: SITE[key] for key in ("service_name", "telegram_bot_username", "admin_telegram_id")
        },
    }


def main():
    url = os.environ["SEED_POSTGRES_URL"]
    legacy_users()
    stores = SimpleNamespace(
        postgres_url=lambda: make_url(url), redis_url=lambda: os.environ["SEED_REDIS_URL"]
    )
    # fca70ae accepts Heleket webhooks and recovers Heleket checkouts, but no longer offers it
    # for new orders. Offer it in this process only while the fixture orders are created, so
    # the Heleket rows are written by the same code paths, then restore the shipped method list.
    shipped = dict(CHECKOUT_PROVIDERS)
    CHECKOUT_PROVIDERS.pop("telegram_stars")
    CHECKOUT_PROVIDERS["heleket"] = heleket
    runtime = Runtime(stores)
    if runtime.commerce is None:
        runtime.configure()  # The startup swallows the reason; repeat it to show the error.
    try:
        panel = Panel()
        runtime.panel.client.close()
        runtime.panel.client = httpx.Client(
            base_url="https://panel.example.com/api/", transport=httpx.MockTransport(panel.handle)
        )
        runtime.commerce.connection_provider = SimpleNamespace(get=lambda url: [])
        basic = runtime.web.save_plan(
            dict(
                plan_name="Базовый",
                months="1",
                price="199",
                device_limit="2",
                traffic_limit_bytes="0",
                internal_squads=SQUAD_BASIC,
                description="Два устройства, безлимитный трафик.",
                periods_text="30:1:0\n90:3:10\n180:6:15",
            ),
            "fixture-plan-basic",
        )
        family = runtime.web.save_plan(
            dict(
                plan_name="Семейный",
                months="1",
                price="349",
                device_limit="5",
                traffic_limit_bytes="0",
                internal_squads=SQUAD_FAMILY,
                description="Пять устройств для всей семьи.",
                periods_text="30:1:0\n365:12:20",
            ),
            "fixture-plan-family",
        )
        runtime.refresh_mappings()
        account(runtime, OWNER)
        trial = account(runtime, 100000003)
        runtime.commerce.trial(trial)
        runtime.commerce.run_jobs()
        paid = {}
        for telegram_id, provider, product, days in (
            (100000004, "platega", basic, 30),
            (100000005, "cryptobot", family, 365),
            (100000006, "heleket", basic, 90),
        ):
            created, invoice_id = order(runtime, telegram_id, product, days, provider)
            pay(runtime, provider, created, invoice_id)
            paid[provider] = account(runtime, telegram_id)
        for telegram_id, provider, product, days in (
            (100000007, "platega", basic, 180),
            (100000008, "cryptobot", basic, 30),
            (100000009, "heleket", family, 30),
        ):
            order(runtime, telegram_id, product, days, provider)
        # RUB money balance (credit_reserved stays 0) through the owner's credit adjustment,
        # the path fca70ae offers for it; shop_0025 moves it into the main balance.
        for telegram_id, amount, operation in (
            (100000004, "250.00", "fixture-credit-outage"),
            (100000002, "120.50", "fixture-credit-refund"),
        ):
            runtime.admin.adjust_credit(
                runtime.web.actor(),
                account(runtime, telegram_id),
                amount,
                "RUB",
                "owner_adjustment",
                operation,
                "Компенсация за перерыв в работе",
            )
        CHECKOUT_PROVIDERS.clear()
        CHECKOUT_PROVIDERS.update(shipped)
        runtime._initialize_methods()
        # Legal links last: once documents exist, purchases need a recorded consent first.
        runtime.configuration.update(
            {
                "terms_url": "https://example.com/legal/terms",
                "terms_version": "2026-11-01",
                "privacy_url": "https://example.com/legal/privacy",
                "privacy_version": "2026-11-01",
            }
        )
        runtime.commerce.run_jobs()
        dashboard = runtime.commerce.dashboard(paid["platega"])
        subscription = dashboard["subscriptions"][0]
        if not subscription.get("connection_url"):
            raise SystemExit("The paid subscription has no panel binding.")
    finally:
        install(None)
        runtime.close()
    print(json.dumps(manifest(url, subscription["id"], paid["platega"]), ensure_ascii=False))


if __name__ == "__main__":
    main()
