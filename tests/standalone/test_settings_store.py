"""Standalone settings on a fresh database: old keys, new rows, env and soft reading (row 2.1)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL
from werkzeug.security import check_password_hash

from shop_bot.db.settings import ENV_KEYS
from shop_bot.services.settings import BOOLEAN_KEYS, SECRET_KEYS, TEXT_KEYS
from shop_bot.standalone import StandaloneContext
from shop_bot.standalone import settings as standalone
from vless_shopbot_core.errors import SettingsInvalid
from vless_shopbot_core.models import ShopScope
from vless_shopbot_infrastructure.db import Database, Setting

SCOPE = ShopScope(shop_id="instance-a21", bot_id="shop", bot_code="std021", tg_bot_id=7_100_000_021)
TOKEN = "7000000021:" + "a" * 35


@pytest.fixture
def ctx(standalone_database: URL) -> Iterator[StandaloneContext]:
    context = StandaloneContext(db=Database(standalone_database), scope=SCOPE, env={})
    try:
        yield context
    finally:
        context.db.engine.dispose()


def _put(ctx: StandaloneContext, values: dict[str, object]) -> None:
    """Rows as an old installation left them: `site:` strings and JSON rows."""
    with ctx.db.transaction() as session:
        for key, value in values.items():
            session.merge(Setting(key=key, value=value))


def _rows(ctx: StandaloneContext) -> dict[str, object]:
    with ctx.db.engine.connect() as connection:
        rows = connection.execute(text("SELECT key, value::text FROM v5_settings"))
        return {key: json.loads(value) for key, value in rows}


def test_map_covers_every_old_key_of_the_settings_form() -> None:
    old = TEXT_KEYS | BOOLEAN_KEYS | SECRET_KEYS | ENV_KEYS
    assert old - set(standalone.OLD_KEYS) - standalone.REMOVED_KEYS == set()
    assert set(standalone.OLD_KEYS).isdisjoint(standalone.REMOVED_KEYS)


async def test_invalid_old_value_warns_keeps_storage_and_saving_fixes_it(ctx) -> None:
    _put(ctx, {"site:trial_duration_days": {"value": "400"}, "site:service_name": {"value": "A"}})
    source, editor = standalone.make(ctx)
    loaded = await source.load(SCOPE)
    assert [w.path for w in loaded.warnings] == ["trial.days"]
    assert loaded.settings.trial.days == 3 and loaded.settings.brand.name == "A"
    form = await editor.form()
    assert [e.code for e in form.field("trial.days").errors] == ["out_of_range"]
    assert _rows(ctx)["site:trial_duration_days"] == {"value": "400"}

    revision = await source.revision(SCOPE)
    await editor.save({"trial.days": 3}, "owner")  # the default value, typed in to fix it
    assert (await source.load(SCOPE)).warnings == ()
    assert _rows(ctx)["site:trial_duration_days"] == {"value": "3"}
    assert await source.revision(SCOPE) != revision


async def test_trial_switched_off_by_the_old_flag(ctx) -> None:
    _put(
        ctx, {"site:trial_enabled": {"value": "false"}, "site:trial_duration_days": {"value": "7"}}
    )
    source, editor = standalone.make(ctx)
    assert (await source.load(SCOPE)).settings.trial.days == 0
    await editor.save({"trial.days": 5}, "owner")
    rows = _rows(ctx)
    assert rows["site:trial_enabled"] == {"value": "true"}
    assert rows["site:trial_duration_days"] == {"value": "5"}


async def test_texts_go_both_ways_between_the_old_keys_and_the_form(ctx) -> None:
    _put(
        ctx,
        {
            "site:bot_welcome_message": {"value": "Fast <VPN> {brand} & more"},
            "site:faq_promos": {"value": ""},  # cleared in the old form: the standard text
        },
    )
    source, editor = standalone.make(ctx)
    overrides = (await source.load(SCOPE)).settings.texts.overrides
    assert overrides == {"welcome": "Fast &lt;VPN&gt; {{brand}} &amp; more"}

    # A plain override goes to the old key of /messages, one with markup to the new row.
    await editor.save(
        {"texts.overrides": {"about": "About &amp; us", "welcome": "<b>Hi</b>, {brand}"}},
        "owner",
    )
    rows = _rows(ctx)
    assert rows["site:about_text"] == {"value": "About & us"}
    assert rows["site:bot_welcome_message"] == {"value": ""}
    assert json.loads(rows["site:shop.texts.overrides"]["value"]) == {
        "welcome": "<b>Hi</b>, {brand}"
    }
    loaded = (await source.load(SCOPE)).settings.texts.overrides
    assert loaded == {"about": "About &amp; us", "welcome": "<b>Hi</b>, {brand}"}

    # Later edits in /messages still reach the bot.
    _put(ctx, {"site:about_text": {"value": "New <about>"}})
    assert (await source.load(SCOPE)).settings.texts.overrides["about"] == "New &lt;about&gt;"
    # Also for a text whose override with markup lives in the new row.
    _put(ctx, {"site:bot_welcome_message": {"value": "Hello again"}})
    assert (await source.load(SCOPE)).settings.texts.overrides["welcome"] == "Hello again"

    await editor.save({"texts.overrides": {}}, "owner")
    assert (await source.load(SCOPE)).settings.texts.overrides == {}
    assert _rows(ctx)["site:about_text"] == {"value": ""}


async def test_referral_levels_keep_the_old_first_level_and_discounts_row(ctx) -> None:
    _put(ctx, {"site:referral_percentage": {"value": "7"}})
    source, editor = standalone.make(ctx)
    assert (await source.load(SCOPE)).settings.referrals.levels == [7]
    await editor.save({"referrals.levels": "15, 5", "referrals.enabled": False}, "owner")
    rows = _rows(ctx)
    assert rows["site:referral_percentage"] == {"value": "15"}
    assert rows["site:enable_referrals"] == {"value": "false"}
    assert rows["discounts"]["referral_percent"] == "15"
    assert rows["discounts"]["referrals_enabled"] is False
    assert (await source.load(SCOPE)).settings.referrals.levels == [15, 5]


async def test_toggling_referrals_keeps_the_effective_percents(ctx) -> None:
    # As in the fca70ae dump: stale site rows, the old runtime read the discounts row.
    _put(
        ctx,
        {
            "site:enable_referrals": {"value": "true"},
            "site:referral_percentage": {"value": "3"},
            "site:referral_discount": {"value": "1"},
            "site:discount_cap": {"value": "50"},
            "site:bonus_cap": {"value": "30"},
            "discounts": {
                "referrals_enabled": True,
                "cap": "100",
                "bonus_cap": "100",
                "secondary": [],
                "referral_percent": "10",
                "referral_welcome": {"enabled": True, "percent": "5"},
            },
        },
    )
    source, editor = standalone.make(ctx)
    before = (await source.load(SCOPE)).settings.referrals
    assert (before.levels, before.welcome_percent, before.cap) == ([10], 5, 100)
    await editor.save({"referrals.enabled": False}, "owner")
    await editor.save({"referrals.enabled": True}, "owner")
    discounts = _rows(ctx)["discounts"]
    assert discounts["referral_percent"] == "10"
    assert discounts["referral_welcome"] == {"enabled": True, "percent": "5"}
    assert (discounts["cap"], discounts["bonus_cap"]) == ("100", "100")
    assert (await source.load(SCOPE)).settings.referrals == before


async def test_payment_methods_row_goes_both_ways(ctx) -> None:
    methods = [
        {"id": "platega", "enabled": False},
        {"id": "telegram_stars", "enabled": True},
    ]
    row = {"version": 2, "minimum_subscription_amount": "0.01", "methods": methods}
    _put(ctx, {"payment_methods": row})
    source, editor = standalone.make(ctx)
    payments = (await source.load(SCOPE)).settings.payments
    assert payments.methods == {"platega": False}
    assert payments.stars_enabled is True and str(payments.stars_rate) == "1.00"
    assert payments.min_payment_kop == 1

    await editor.save(
        {
            "payments.stars_enabled": False,
            "payments.methods": {"platega": True, "cryptobot": True},
            "payments.min_payment_kop": 150,
        },
        "owner",
    )
    stored = _rows(ctx)["payment_methods"]
    assert stored["methods"] == [
        {"id": "platega", "enabled": True},
        {"id": "telegram_stars", "enabled": False},
    ]
    assert stored["minimum_subscription_amount"] == "1.5" and stored["version"] > 2
    extra = json.loads(_rows(ctx)["site:shop.payments.methods"]["value"])
    assert extra == {"cryptobot": True}  # the old row does not list it
    payments = (await source.load(SCOPE)).settings.payments
    assert payments.methods == {"platega": True, "cryptobot": True}
    assert payments.stars_enabled is False and payments.min_payment_kop == 150

    # The Telegram admin switches a method later: the source follows the row.
    switched = {**stored, "methods": [{"id": "platega", "enabled": False}, *stored["methods"][1:]]}
    _put(ctx, {"payment_methods": switched})
    assert (await source.load(SCOPE)).settings.payments.methods["platega"] is False


async def test_payments_without_the_old_row_use_new_rows(ctx) -> None:
    source, editor = standalone.make(ctx)
    assert (await source.load(SCOPE)).settings.payments.min_payment_kop == 100  # spec 3.7
    await editor.save({"payments.min_payment_kop": 250, "payments.methods": {"sbp": True}}, "o")
    rows = _rows(ctx)
    assert "payment_methods" not in rows
    assert json.loads(rows["site:shop.payments.min_payment_kop"]["value"]) == 250
    assert (await source.load(SCOPE)).settings.payments.min_payment_kop == 250


async def test_external_squad_goes_both_ways_with_panel_mapping(ctx) -> None:
    squad = "0c0ffee0-0000-4000-8000-0000000000aa"
    _put(ctx, {"panel_mapping": {"external_squad_uuid": None, "project_prefix": "shop"}})
    source, editor = standalone.make(ctx)
    await editor.save({"install.panel.external_squad": squad}, "owner")
    mapping = _rows(ctx)["panel_mapping"]
    assert mapping == {"external_squad_uuid": squad, "project_prefix": "shop"}
    _put(ctx, {"panel_mapping": {"external_squad_uuid": None, "project_prefix": "shop"}})
    install, _ = await source.install()
    assert install.panel.external_squad is None
    assert "site:install.panel.external_squad" not in _rows(ctx)


async def test_withdrawal_minimums_go_to_the_old_key_while_equal(ctx) -> None:
    _put(ctx, {"site:minimum_withdrawal": {"value": "100"}})
    source, editor = standalone.make(ctx)
    path = "referrals.withdrawal.min_kop."
    await editor.save(
        {path + method: 25_000 for method in ("sbp", "card", "usdt_trc20", "ton")}, "o"
    )
    rows = _rows(ctx)
    assert rows["site:minimum_withdrawal"] == {"value": "250"}
    _put(ctx, {"site:minimum_withdrawal": {"value": "300"}})  # the old screen still applies
    assert (await source.load(SCOPE)).settings.referrals.withdrawal.min_kop.card == 30_000

    await editor.save({path + "ton": 50_000}, "owner")
    minimums = (await source.load(SCOPE)).settings.referrals.withdrawal.min_kop
    assert (minimums.card, minimums.ton) == (30_000, 50_000)
    assert json.loads(_rows(ctx)["site:shop." + path + "ton"]["value"]) == 50_000


async def test_a_group_with_a_stored_invalid_value_saves_only_when_it_is_fixed(ctx) -> None:
    _put(ctx, {"site:discount_cap": {"value": "150"}, "site:service_name": {"value": "A"}})
    source, editor = standalone.make(ctx)
    assert [w.path for w in (await source.load(SCOPE)).warnings] == ["referrals.cap"]
    with pytest.raises(SettingsInvalid) as error:
        await editor.save({"referrals.welcome_percent": "7"}, "owner")
    assert [(e.path, e.code) for e in error.value.errors] == [("referrals.cap", "stored_invalid")]
    assert _rows(ctx)["site:discount_cap"] == {"value": "150"}

    await editor.save({"brand.name": "B"}, "owner")  # another group saves
    await editor.save({"referrals.welcome_percent": "7", "referrals.cap": "60"}, "owner")
    loaded = await source.load(SCOPE)
    assert loaded.warnings == () and loaded.settings.referrals.cap == 60


async def test_env_wins_and_locks_install_fields(ctx) -> None:
    ctx.env = {"TELEGRAM_BOT_TOKEN": TOKEN, "ADMIN_TELEGRAM_ID": "111, 222"}
    _put(ctx, {"site:admin_telegram_id": {"value": "333"}})
    source, editor = standalone.make(ctx)
    install, warnings = await source.install()
    assert warnings == ()
    assert install.telegram.token.get_secret_value() == TOKEN
    assert install.telegram.admin_ids == [111, 222]

    form = await editor.form()
    assert form.field("install.telegram.token").locked_by == "TELEGRAM_BOT_TOKEN"
    assert form.field("install.telegram.token").value is None  # secrets are never echoed
    assert form.field("install.panel.url").locked_by is None
    with pytest.raises(SettingsInvalid) as error:
        await editor.save({"install.telegram.admin_ids": "444"}, "owner")
    assert [(e.path, e.code) for e in error.value.errors] == [
        ("install.telegram.admin_ids", "locked")
    ]
    assert _rows(ctx)["site:admin_telegram_id"] == {"value": "333"}


async def test_install_save_writes_old_keys_and_hashes_the_password(ctx) -> None:
    _put(ctx, {"site:remnawave_api_token": {"value": "old-panel-token"}})
    source, editor = standalone.make(ctx)
    await editor.save(
        {
            "install.panel.url": "https://panel.example.com",
            "install.panel.token": "",  # empty secret: the saved one stays
            "install.web_login.password": "a-long-fake-password",
            "install.maintenance": True,
        },
        "owner",
    )
    rows = _rows(ctx)
    assert rows["site:remnawave_base_url"] == {"value": "https://panel.example.com"}
    assert rows["site:remnawave_api_token"] == {"value": "old-panel-token"}
    assert rows["maintenance"] == {"enabled": True}
    assert check_password_hash(rows["site:panel_password_hash"]["value"], "a-long-fake-password")
    install, _ = await source.install()
    assert install.maintenance is True and install.web_login.password is None
    assert install.panel.token.get_secret_value() == "old-panel-token"


async def test_invalid_install_value_warns_with_its_path(ctx) -> None:
    _put(
        ctx,
        {
            "site:remnawave_base_url": {"value": "ftp://panel.example.com"},
            "site:platega_merchant_id": {"value": "0c0ffee0-0000-4000-8000-000000000001"},
        },
    )
    source, _ = standalone.make(ctx)
    install, warnings = await source.install()
    assert {w.path for w in warnings} == {
        "install.panel.url",
        "install.merchant.platega.secret",
    }
    assert install.panel.url is None and install.merchant.platega.merchant_id is None


async def test_save_rejects_errors_of_both_sections_and_writes_nothing(ctx) -> None:
    source, editor = standalone.make(ctx)
    before = _rows(ctx)
    with pytest.raises(SettingsInvalid) as error:
        await editor.save(
            {"brand.name": "B", "trial.days": -1, "install.panel.url": "not a link"}, "owner"
        )
    assert {e.path for e in error.value.errors} == {"trial.days", "install.panel.url"}
    assert _rows(ctx) == before


async def test_form_has_shop_and_install_groups(ctx) -> None:
    _, editor = standalone.make(ctx)
    form = await editor.form()
    sections = {group.section for group in form.groups}
    assert sections == {"shop", "install"}
    assert form.field("brand.name") is not None
    assert form.field("install.telegram.token") is not None
    assert form.field("shop.brand.name") is None


async def test_a_foreign_scope_is_refused(ctx) -> None:
    source, _ = standalone.make(ctx)
    with pytest.raises(LookupError):
        await source.load(replace(SCOPE, shop_id="other"))


async def test_invalid_env_value_points_to_env_and_does_not_block_its_group(ctx) -> None:
    ctx.env = {"REMNAWAVE_BASE_URL": "ftp://panel.example.com"}
    source, editor = standalone.make(ctx)
    _, warnings = await source.install()
    assert [(w.path, w.code) for w in warnings] == [("install.panel.url", "env_invalid")]
    assert "REMNAWAVE_BASE_URL" in warnings[0].message and ".env" in warnings[0].message
    await editor.save({"install.panel.subscription_hosts": "sub.example.com"}, "owner")
    install, _ = await source.install()
    assert install.panel.subscription_hosts == ["sub.example.com"]


@pytest.mark.parametrize(
    ("stored", "env", "expected"),
    [
        ("101", {}, ("101",)),
        ("101, 102, 101", {}, ("101", "102")),
        ("101", {"ADMIN_TELEGRAM_ID": "103,104"}, ("103", "104")),
        ("101,102", {"ADMIN_TELEGRAM_ID": "not-an-id"}, ()),
        ("not-an-id", {}, ()),
        (None, {}, ()),
    ],
)
async def test_the_sync_admin_list_is_the_install_reading(ctx, stored, env, expected) -> None:
    """`current_admin_ids` reads `install.telegram.admin_ids` as `install()` does (row 3.7)."""
    if stored is not None:
        _put(ctx, {"site:admin_telegram_id": {"value": stored}})
    ctx = replace(ctx, env=env)
    source, _ = standalone.make(ctx)
    install, _ = await source.install()
    assert standalone.current_admin_ids(ctx.db, env) == expected
    assert tuple(str(value) for value in install.telegram.admin_ids) == expected


async def test_the_live_channel_is_read_per_revision_and_an_outage_is_temporary(
    ctx, monkeypatch
) -> None:
    """Review of ce1de59: the guard's channel read parses once per revision, retries a blip."""
    from sqlalchemy.exc import OperationalError

    from vless_shopbot_core.errors import TemporaryFailure

    _put(ctx, {"site:channel_url": {"value": "https://t.me/example_vpn?utm=1"}})
    loads = []
    real = standalone.load_stored
    monkeypatch.setattr(standalone, "load_stored", lambda raw: loads.append(1) or real(raw))
    channel = standalone.live_channel(ctx.db)
    assert await channel() == "@example_vpn"
    assert await channel() == "@example_vpn"
    assert len(loads) == 1
    _put(ctx, {"site:channel_url": {"value": "https://t.me/example_vpn_new"}})
    assert await channel() == "@example_vpn_new"
    assert len(loads) == 2

    def outage(*args, **kwargs):
        raise OperationalError("SELECT 1", {}, Exception("server closed the connection"))

    monkeypatch.setattr(standalone, "_snapshot_in", outage)
    with pytest.raises(TemporaryFailure):
        await channel()


async def test_the_sync_admin_list_drops_bad_items_and_keeps_the_rest(ctx, caplog) -> None:
    """Review of 9223f0c: per item, as before; the settings screen refuses the whole value."""
    _put(ctx, {"site:admin_telegram_id": {"value": "101, abc, -5, 102"}})
    caplog.set_level("WARNING")
    assert standalone.current_admin_ids(ctx.db, {}) == ("101", "102")
    [line] = [r.getMessage() for r in caplog.records if "admin_ids" in r.getMessage()]
    assert line == "operation=admin_ids result=dropped count=2"
    source, _ = standalone.make(replace(ctx, env={}))
    install, warnings = await source.install()
    assert install.telegram.admin_ids == []
    assert [w.path for w in warnings] == ["install.telegram.admin_ids"]
