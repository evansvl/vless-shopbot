"""Form description, patches and the setup wizard built from the schema (plan 5.2-5.6)."""

import json
from dataclasses import asdict
from decimal import Decimal

import pytest
from pydantic import SecretStr

from vless_shopbot_core.errors import SettingsInvalid
from vless_shopbot_core.models import CAPABILITIES, FieldError
from vless_shopbot_core.settings import (
    GROUPS,
    WIZARD_STEPS,
    Choice,
    InstallSettings,
    ShopSettings,
    StandaloneSettings,
    apply_patch,
    describe,
    first_open_step,
    leaves,
    missing_required,
)

TOKEN = "7012345678:" + "B" * 35
PANEL_TOKEN = "panel-token-very-secret"
SECRETS = (TOKEN, PANEL_TOKEN, "platega-secret-value", "new-password-123")


def configured():
    return StandaloneSettings.model_validate(
        {
            "shop": {"brand": {"name": "Example VPN"}},
            "install": {
                "telegram": {"token": TOKEN, "admin_ids": [123456789]},
                "panel": {"url": "https://panel.example", "token": PANEL_TOKEN},
                "merchant": {
                    "platega": {
                        "merchant_id": "3f2b1c4d-1234-4abc-9def-0123456789ab",
                        "secret": "platega-secret-value",
                    }
                },
            },
        }
    )


def as_json(form):
    return json.dumps(asdict(form), ensure_ascii=False, default=str)


# Schema hints


def test_every_leaf_has_hints_from_the_catalog():
    group_ids = {group.id for group in GROUPS}
    seen = set()
    for leaf in leaves(StandaloneSettings):
        assert leaf.ui.label, leaf.path
        assert leaf.ui.group in group_ids, leaf.path
        assert leaf.ui.capability is None or leaf.ui.capability in CAPABILITIES, leaf.path
        assert leaf.path not in seen
        seen.add(leaf.path)
    assert "shop.version" not in seen  # service field, not shown


def test_modes_shop_is_shared_install_is_standalone_only():
    platform_constants = {"shop.payments.min_payment_kop"}  # spec 3.7: fixed in hosted
    for leaf in leaves(StandaloneSettings):
        shared = leaf.path.startswith("shop.") and leaf.path not in platform_constants
        expected = "both" if shared else "standalone"
        assert leaf.ui.modes == expected, leaf.path


def test_spec_84_fields_are_in_the_schema():
    shop_paths = {leaf.path for leaf in leaves(ShopSettings)}
    assert {
        "balance.enabled",
        "referrals.levels",
        "referrals.welcome_percent",
        "referrals.withdrawal.enabled",
        "referrals.withdrawal.methods",
        "referrals.withdrawal.min_kop.sbp",
        "referrals.withdrawal.min_kop.card",
        "referrals.withdrawal.min_kop.usdt_trc20",
        "referrals.withdrawal.min_kop.ton",
        "menu.show_expiry",
        "documents.refund_hours",
        "documents.clients",
        "support.extra_contact",
        "payments.stars_rate",
        "trial.days",
        "reminders.hours_before",
    } <= shop_paths


def test_hints_are_in_the_json_schema_for_the_cabinet():
    schema = ShopSettings.model_json_schema()
    brand = schema["$defs"]["BrandSettings"]["properties"]["name"]
    assert brand["ui"]["label"] == "Название сервиса"
    assert brand["ui"]["group"] == "brand_support"


# Form


def test_secrets_are_never_echoed():
    form = describe(StandaloneSettings, configured(), mode="standalone")
    token = form.field("install.telegram.token")
    assert token.secret and token.widget == "secret"
    assert token.value is None and token.has_value is True
    password = form.field("install.web_login.password")
    assert password.value is None and password.has_value is False
    dumped = as_json(form)
    for secret in SECRETS[:3]:
        assert secret not in dumped


def test_secrets_are_not_echoed_from_raw_input_either():
    raw = {"install.telegram.token": "bad", "install.web_login.password": "new-password-123"}
    errors = (FieldError("install.telegram.token", "secret_format", "Токен не подходит."),)
    form = describe(StandaloneSettings, raw, mode="standalone", errors=errors)
    assert form.field("install.web_login.password").has_value is True
    dumped = as_json(form)
    assert "new-password-123" not in dumped
    assert '"bad"' not in dumped


def test_form_order_is_stable_and_follows_the_group_catalog():
    first = describe(StandaloneSettings, configured(), mode="standalone")
    second = describe(StandaloneSettings, StandaloneSettings(), mode="standalone")
    order = [group.id for group in first.groups]
    assert order == [group.id for group in GROUPS]
    assert [[f.path for f in g.fields] for g in first.groups] == [
        [f.path for f in g.fields] for g in second.groups
    ]
    brand = first.groups[0]
    assert [f.path for f in brand.fields] == [
        "shop.brand.name",
        "shop.support.extra_contact",
    ]
    withdrawal = next(g for g in first.groups if g.id == "withdrawal")
    assert [f.path for f in withdrawal.fields] == [
        "shop.referrals.withdrawal.enabled",
        "shop.referrals.withdrawal.methods",
        "shop.referrals.withdrawal.min_kop.sbp",
        "shop.referrals.withdrawal.min_kop.card",
        "shop.referrals.withdrawal.min_kop.usdt_trc20",
        "shop.referrals.withdrawal.min_kop.ton",
    ]
    sections = [group.section for group in first.groups]
    assert sections == sorted(sections, key=["shop", "install"].index)


def test_hosted_form_has_no_install_group():
    form = describe(ShopSettings, ShopSettings(), mode="hosted")
    assert {group.section for group in form.groups} == {"shop"}
    assert form.field("brand.name").label == "Название сервиса"
    assert describe(StandaloneSettings, None, mode="hosted").field("install.panel.url") is None


def test_values_are_json_friendly():
    shop = ShopSettings.model_validate(
        {"referrals": {"levels": ["10", "2.5"]}, "payments": {"stars_rate": "1.3"}}
    )
    form = describe(ShopSettings, shop, mode="standalone")
    assert form.field("referrals.levels").value == ["10", "2.5"]
    assert form.field("payments.stars_rate").value == "1.3"
    assert form.field("referrals.withdrawal.min_kop.ton").value == 10_000
    assert form.field("referrals.withdrawal.min_kop.ton").widget == "money"
    json.dumps(asdict(form), ensure_ascii=False)


TEAM_PATHS = {"payments.stars_enabled", "payments.stars_rate"}


def form_paths(form):
    return {field.path for group in form.groups for field in group.fields}


def test_team_scope_marks_settings_kept_in_teams_by_spec_84():
    team = {leaf.path for leaf in leaves(ShopSettings) if leaf.ui.scope == "team"}
    assert team == TEAM_PATHS
    assert all(leaf.ui.scope == "bot" for leaf in leaves(InstallSettings))


def test_hosted_bot_form_shows_bot_scope_and_team_form_team_scope():
    bot_form = form_paths(describe(ShopSettings, None, mode="hosted"))
    assert bot_form == form_paths(describe(ShopSettings, None, mode="hosted", scope="bot"))
    assert not bot_form & TEAM_PATHS
    assert "brand.name" in bot_form and "payments.methods" in bot_form
    team_form = describe(ShopSettings, None, mode="hosted", scope="team")
    assert form_paths(team_form) == TEAM_PATHS
    assert [group.id for group in team_form.groups] == ["payments"]


def test_standalone_form_shows_both_scopes():
    paths = form_paths(describe(StandaloneSettings, None, mode="standalone"))
    assert {f"shop.{path}" for path in TEAM_PATHS} <= paths
    assert "shop.brand.name" in paths


def test_static_and_runtime_choices():
    form = describe(
        ShopSettings,
        None,
        mode="hosted",
        choices={"payments.methods": [Choice("sbp", "СБП"), Choice("card", "Карта")]},
    )
    methods = form.field("referrals.withdrawal.methods")
    assert methods.widget == "multiselect"
    assert [c.value for c in methods.choices] == ["sbp", "card", "usdt_trc20", "ton"]
    assert methods.choices[0].label == "СБП по номеру телефона"
    assert [c.value for c in form.field("payments.methods").choices] == ["sbp", "card"]


def test_capabilities_hide_fields_of_missing_features():
    form = describe(ShopSettings, None, mode="hosted", capabilities={"promos"})
    assert form.field("referrals.levels") is None
    assert form.field("referrals.bonus_cap") is None
    assert form.field("balance.enabled") is not None
    everything = describe(ShopSettings, None, mode="hosted", capabilities=None)
    assert everything.field("referrals.bonus_cap") is not None


def test_env_locks_are_shown():
    form = describe(
        StandaloneSettings,
        configured(),
        mode="standalone",
        locked={"install.panel.token", "install.panel.url"},
    )
    assert form.field("install.panel.token").locked_by == "REMNAWAVE_API_TOKEN"
    assert form.field("install.panel.url").locked_by == "REMNAWAVE_BASE_URL"
    assert form.field("install.panel.webhook_secret").locked_by is None
    named = describe(
        StandaloneSettings, None, mode="standalone", locked={"install.maintenance": "X"}
    )
    assert named.field("install.maintenance").locked_by == "X"


def test_errors_attach_to_fields_and_raw_values_are_shown_back():
    raw = {"shop": {"trial": {"days": "400"}, "referrals": {"levels": "10, abc"}}}
    errors = (
        FieldError("shop.trial.days", "out_of_range", "Пробный период: от 0 до 365 дней."),
        FieldError("shop.referrals.levels.1", "decimal_parsing", "Нужно число."),
        FieldError("", "settings_invalid", "Проверьте поля."),
    )
    form = describe(StandaloneSettings, raw, mode="standalone", errors=errors)
    days = form.field("shop.trial.days")
    assert days.value == "400" and days.errors == errors[:1]
    assert form.field("shop.referrals.levels").errors == errors[1:2]
    assert form.field("shop.referrals.levels").value == "10, abc"
    assert form.errors == errors


# Patches


def test_patch_applies_form_strings():
    shop = apply_patch(
        ShopSettings,
        ShopSettings(),
        {
            "brand.name": "Example VPN",
            "referrals.levels": "10, 3, 1",
            "payments.stars_enabled": "true",
            "payments.stars_rate": "1,30",
            "balance.enabled": True,
        },
    )
    assert shop.brand.name == "Example VPN"
    assert shop.referrals.levels == [Decimal(10), Decimal(3), Decimal(1)]
    assert shop.payments.stars_rate == Decimal("1.30")
    assert shop.balance.enabled is True


def test_empty_secret_keeps_the_saved_one():
    saved = configured()
    updated = apply_patch(
        StandaloneSettings,
        saved,
        {"install.telegram.token": "", "install.panel.token": None, "shop.trial.days": 7},
    )
    assert updated.install.telegram.token.get_secret_value() == TOKEN
    assert updated.install.panel.token.get_secret_value() == PANEL_TOKEN
    assert updated.shop.trial.days == 7
    replaced = apply_patch(StandaloneSettings, saved, {"install.panel.token": "new-panel-token"})
    assert replaced.install.panel.token == SecretStr("new-panel-token")


def test_patch_rejects_locked_unknown_and_readonly_fields():
    with pytest.raises(SettingsInvalid) as caught:
        apply_patch(
            StandaloneSettings,
            configured(),
            {
                "install.panel.url": "https://other.example",
                "shop.brand.slogan": "x",
                "install.telegram.bot_code": "k7m2x9",
                "shop.trial.days": 400,
            },
            locked={"install.panel.url"},
        )
    assert [(e.path, e.code) for e in caught.value.errors] == [
        ("install.panel.url", "locked"),
        ("shop.brand.slogan", "unknown"),
        ("install.telegram.bot_code", "readonly"),
        ("shop.trial.days", "out_of_range"),
    ]


@pytest.mark.parametrize("levels", ["0, 5", "0, 0, 1", [0, 5, 0]])
def test_zero_first_level_with_nonzero_next_levels_is_rejected(levels):
    with pytest.raises(SettingsInvalid) as caught:
        apply_patch(ShopSettings, None, {"referrals.levels": levels})
    assert caught.value.errors == (
        FieldError(
            "referrals.levels",
            "levels_first_zero",
            "У первого уровня 0%, а у следующих нет. "
            "Задайте процент первого уровня или обнулите остальные.",
        ),
    )


@pytest.mark.parametrize(
    ("levels", "expected"),
    [("10, 0, 0", ["10"]), ("10, 5, 0", ["10", "5"]), ("0, 0", ["0"]), ("0", ["0"])],
)
def test_trailing_zero_levels_are_dropped(levels, expected):
    shop = apply_patch(ShopSettings, None, {"referrals.levels": levels})
    assert describe(ShopSettings, shop, mode="hosted").field("referrals.levels").value == expected


def test_patch_reports_coherence_errors_by_field():
    with pytest.raises(SettingsInvalid) as caught:
        apply_patch(ShopSettings, None, {"payments.stars_enabled": True})
    assert caught.value.errors == (
        FieldError(
            "payments.stars_rate",
            "required",
            "Укажите курс звёзд: без него оплату звёздами не включить.",
        ),
    )
    # Erasing the rate while stars are on is rejected too (spec 8.4).
    stars = apply_patch(
        ShopSettings, None, {"payments.stars_enabled": True, "payments.stars_rate": "1.3"}
    )
    with pytest.raises(SettingsInvalid):
        apply_patch(ShopSettings, stars, {"payments.stars_rate": ""})


def test_patch_from_raw_mapping_with_old_invalid_value_reports_it():
    with pytest.raises(SettingsInvalid) as caught:
        apply_patch(ShopSettings, {"trial": {"days": 36500}}, {"brand.name": "Example VPN"})
    assert [e.path for e in caught.value.errors] == ["trial.days"]


# Wizard


def test_wizard_steps_follow_plan_53():
    assert [(s.number, s.id, s.title) for s in WIZARD_STEPS] == [
        (1, "telegram", "Бот в Telegram"),
        (2, "panel", "Панель Remnawave"),
        (3, "payments", "Оплата"),
        (4, "shop", "Магазин"),
        (5, "tariff", "Первый тариф"),
        (6, "launch", "Запуск"),
    ]
    steps = {step.id: step for step in WIZARD_STEPS}
    assert steps["telegram"].fields == (
        "install.telegram.token",
        "install.telegram.admin_ids",
        "install.telegram.updates",
    )
    assert steps["telegram"].check == "telegram"
    assert "install.panel.token" in steps["panel"].fields
    assert {"install.merchant.platega.secret", "shop.payments.stars_rate"} <= set(
        steps["payments"].fields
    )
    assert steps["shop"].fields == (
        "shop.brand.name",
        "shop.support.extra_contact",
        "shop.channel.url",
        "shop.channel.required",
    )
    assert steps["tariff"].fields == () and steps["launch"].fields == ()
    known = {leaf.path for leaf in leaves(StandaloneSettings)}
    assert all(path in known for step in WIZARD_STEPS for path in step.fields)


def test_wizard_opens_on_the_first_step_with_empty_required_fields():
    assert missing_required(StandaloneSettings()) == (
        "shop.brand.name",
        "install.telegram.token",
        "install.telegram.admin_ids",
        "install.panel.url",
        "install.panel.token",
    )
    assert first_open_step(None).id == "telegram"
    partial = {"install.telegram.token": TOKEN, "install.telegram.admin_ids": [1]}
    assert first_open_step(partial).id == "panel"
    assert missing_required(configured()) == ()
    assert first_open_step(configured()) is None


def test_install_settings_alone_validate_without_shop():
    assert InstallSettings.model_validate(configured().install.model_dump()) == configured().install
