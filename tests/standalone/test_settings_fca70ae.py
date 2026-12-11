"""The old-settings map on the fca70ae database (plan 6.2, 7.4).

The dump `tests/fixtures/fca70ae/shop_0023.sql` is restored into its own schema of a fresh
`shopbot_test_*` database and upgraded to the Alembic head. Every `site:*` value in it must land
in its field of `ShopSettings` or `InstallSettings`, or be one of the keys the schema dropped; the
JSON rows the map reads (`discounts`, `payment_methods`) land as well. Loading never changes the
stored rows; saving writes the old keys through `Configuration.update`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from decimal import Decimal
from fnmatch import fnmatch
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

from shop_bot.standalone import StandaloneContext
from shop_bot.standalone import settings as standalone
from vless_shopbot_core.models import ShopScope
from vless_shopbot_core.texts import html_escape
from vless_shopbot_infrastructure.db import Database
from vless_shopbot_infrastructure.migrations import upgrade

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "fca70ae"
BOT_CODE = "site:install.telegram.bot_code"
INSTANCE = "dd17817a-10b7-470f-bdc2-0e1c7de5c380"  # application_instance of the dump

# The dump never stored secrets: the installation passed them in env, and so does the test.
ENV = {
    "TELEGRAM_BOT_TOKEN": "7000000001:" + "x" * 35,
    "REMNAWAVE_API_TOKEN": "fake-remnawave-token",
    "PLATEGA_SECRET": "fake-platega-secret",
    "CRYPTOBOT_TOKEN": "fake-cryptobot-token",
    "HELEKET_API_KEY": "fake-heleket-key",
}

SUPPORT_TEXT = "Пишите в поддержку Example VPN, ответим в течение дня."
ABOUT_TEXT = "Example VPN: синтетический магазин для теста обновления."

# Old `site:` key of the dump -> (field path, value the field must have after the upgrade).
EXPECTED: dict[str, tuple[str, object]] = {
    "service_name": ("shop.brand.name", "Example VPN"),
    "support_user": ("shop.support.extra_contact", "https://t.me/example_vpn_support"),
    "support_text": ("shop.texts.overrides.support_text", html_escape(SUPPORT_TEXT)),
    "about_text": ("shop.texts.overrides.about", html_escape(ABOUT_TEXT)),
    "channel_url": ("shop.channel.url", "https://t.me/example_vpn_news"),
    "force_subscription": ("shop.channel.required", False),
    "android_url": ("shop.instructions.android", "https://example.com/apps/android"),
    "ios_url": ("shop.instructions.ios", "https://example.com/apps/ios"),
    "windows_url": (
        "shop.instructions.windows",
        "https://telegra.ph/Instrukciya-Windows-11-09",
    ),
    "linux_url": ("shop.instructions.linux", "https://telegra.ph/Instrukciya-Linux-11-09"),
    "trial_enabled": ("shop.trial.days", 3),
    "trial_duration_days": ("shop.trial.days", 3),
    "enable_referrals": ("shop.referrals.enabled", True),
    "referral_percentage": ("shop.referrals.levels", [Decimal(10)]),
    "referral_discount": ("shop.referrals.welcome_percent", Decimal(5)),
    # The old runtime and the old form read both caps from the `discounts` row (100), which
    # shadows the stale `site:discount_cap` = 50 and `site:bonus_cap` = 30 of the dump.
    "discount_cap": ("shop.referrals.cap", Decimal(100)),
    "bonus_cap": ("shop.referrals.bonus_cap", Decimal(100)),
    "minimum_withdrawal": ("shop.referrals.withdrawal.min_kop.card", 10_000),
    "telegram_custom_emoji": ("shop.appearance.custom_emoji", False),
    "admin_telegram_id": ("install.telegram.admin_ids", [100000001]),
    "remnawave_base_url": ("install.panel.url", "https://panel.example.com"),
    "remnawave_subscription_hosts": ("install.panel.subscription_hosts", ["sub.example.com"]),
    "platega_merchant_id": (
        "install.merchant.platega.merchant_id",
        UUID("0c0ffee0-0000-4000-8000-000000000001"),
    ),
    "heleket_merchant_id": (
        "install.merchant.heleket.merchant_id",
        UUID("0c0ffee0-0000-4000-8000-000000000002"),
    ),
    "cryptobot_environment": ("install.merchant.cryptobot.environment", "testnet"),
    "panel_login": ("install.web_login.login", "admin"),
}

# Values from the JSON rows (`payment_methods`, `maintenance`) and old defaults.
EXPECTED_ROWS: dict[str, object] = {
    "shop.payments.methods": {"platega": True, "cryptobot": True},
    "shop.payments.stars_enabled": True,
    "shop.payments.stars_rate": Decimal("1.00"),  # stars were on without a saved rate
    "shop.payments.min_payment_kop": 1,  # payment_methods.minimum_subscription_amount "0.01"
    "shop.referrals.withdrawal.min_kop.sbp": 10_000,
    "shop.referrals.withdrawal.min_kop.usdt_trc20": 10_000,
    "shop.referrals.withdrawal.min_kop.ton": 10_000,
    "install.maintenance": False,
    "install.telegram.token": ENV["TELEGRAM_BOT_TOKEN"],
    "install.merchant.platega.secret": ENV["PLATEGA_SECRET"],
}


@pytest.fixture
def fca70ae(standalone_database: URL) -> Iterator[URL]:
    """The fca70ae database in its own schema, upgraded to the head; the URL selects it."""
    schema = "fca_" + uuid4().hex[:8]
    root = create_engine(standalone_database, hide_parameters=True)
    with root.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    root.dispose()
    url = standalone_database.update_query_dict({"options": f"-csearch_path={schema}"})
    engine = create_engine(url, hide_parameters=True)
    try:
        connection = engine.raw_connection()
        try:
            with connection.cursor() as cursor:
                cursor.execute((FIXTURE / "shop_0023.sql").read_text(encoding="utf-8"))
            connection.commit()
        finally:
            connection.close()
        upgrade(engine)
    finally:
        engine.dispose()
    yield url


def _context(url: URL, env: dict[str, str]) -> StandaloneContext:
    scope = ShopScope(shop_id=INSTANCE, bot_id="shop", bot_code="fca701", tg_bot_id=7_000_000_001)
    return StandaloneContext(db=Database(url), scope=scope, env=env)


def _rows(ctx: StandaloneContext) -> dict[str, str]:
    with ctx.db.engine.connect() as connection:
        rows = connection.execute(text("SELECT key, value::text FROM v5_settings"))
        return {key: json.loads(value) for key, value in rows}


def _value(model: object, path: str) -> object:
    for part in path.split("."):
        model = model[part] if isinstance(model, dict) else getattr(model, part)
    if hasattr(model, "get_secret_value"):
        return model.get_secret_value()
    return model


async def test_every_old_value_lands_in_its_field(fca70ae: URL) -> None:
    ctx = _context(fca70ae, ENV)
    try:
        before = _rows(ctx)
        site = {key.removeprefix("site:") for key in before if key.startswith("site:")}
        # shop_0025 moved the dump's cash credit into the main balance and switched it on.
        assert before["site:shop.balance.enabled"] == {"value": "true"}
        site.discard("shop.balance.enabled")
        # shop_0027 generated the bot ID (row 2.5); it has no old key.
        assert re.fullmatch(r'"[b-df-hj-np-tv-xz0-9]{6}"', before[BOT_CODE]["value"])
        site.discard(BOT_CODE.removeprefix("site:"))
        assert site - standalone.REMOVED_KEYS == set(EXPECTED), "a dump key has no expectation"
        assert set(EXPECTED) <= set(standalone.OLD_KEYS)

        source, _ = standalone.make(ctx)
        loaded = await source.load(ctx.scope)
        install, install_warnings = await source.install()
        assert loaded.warnings == () and install_warnings == ()
        both = {"shop": loaded.settings, "install": install}
        for key, (path, expected) in EXPECTED.items():
            mapped = standalone.OLD_KEYS[key].replace("[", ".").removesuffix("]")
            assert fnmatch(path, mapped), (key, mapped)
            assert _value(both, path) == expected, (key, path)
        for path, expected in EXPECTED_ROWS.items():
            assert _value(both, path) == expected, path
        assert set(loaded.settings.texts.overrides) == {"support_text", "about"}
        assert loaded.settings.balance.enabled is True
        assert loaded.settings.instructions.macos is None  # no old key: the default
        assert _rows(ctx) == before, "loading changes nothing in storage"
    finally:
        ctx.db.engine.dispose()


async def test_saving_writes_the_old_keys_and_keeps_removed_ones(fca70ae: URL) -> None:
    ctx = _context(fca70ae, ENV)
    try:
        before = _rows(ctx)
        source, editor = standalone.make(ctx)
        await editor.save(
            {
                "brand.name": "Example VPN Plus",
                "referrals.cap": "40",
                "referrals.levels": "12, 3",
                "trial.days": 0,
                "instructions.macos": "https://example.com/apps/macos",
                "install.panel.url": "https://panel2.example.com",
            },
            "owner",
        )
        after = _rows(ctx)
        assert after["site:service_name"] == {"value": "Example VPN Plus"}
        assert after["site:discount_cap"] == {"value": "40"}
        assert after["discounts"]["cap"] == "40"
        assert after["site:referral_percentage"] == {"value": "12"}
        assert after["discounts"]["referral_percent"] == "12"
        assert json.loads(after["site:shop.referrals.levels"]["value"]) == ["12", "3"]
        assert after["site:trial_enabled"] == {"value": "false"}
        assert after["site:trial_duration_days"] == before["site:trial_duration_days"]
        assert after["site:remnawave_base_url"] == {"value": "https://panel2.example.com"}
        macos = after["site:shop.instructions.macos"]["value"]
        assert json.loads(macos) == "https://example.com/apps/macos"
        for key in standalone.REMOVED_KEYS:
            assert after.get("site:" + key) == before.get("site:" + key), key
        assert after["legal"] == before["legal"]
        assert after["payment_methods"] == before["payment_methods"]
        # Secrets from env were not written to the database.
        assert not any("token" in key or "secret" in key for key in set(after) - set(before))

        loaded = await source.load(ctx.scope)
        assert loaded.warnings == ()
        assert loaded.settings.brand.name == "Example VPN Plus"
        assert loaded.settings.referrals.levels == [Decimal(12), Decimal(3)]
        assert loaded.settings.trial.days == 0
        assert loaded.settings.support.extra_contact == "https://t.me/example_vpn_support"
    finally:
        ctx.db.engine.dispose()
