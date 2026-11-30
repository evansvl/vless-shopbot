"""Stored settings: invalid values fall back to defaults with a warning (plan 6.2, 7.2, spec 8.4)."""

import copy
from decimal import Decimal

from vless_shopbot_core.models import FieldError, LoadedSettings
from vless_shopbot_core.settings import ShopSettings, load_stored


def codes(loaded):
    return {(warning.path, warning.code) for warning in loaded.warnings}


def test_valid_stored_settings_load_without_warnings():
    stored = ShopSettings.model_validate(
        {"brand": {"name": "Example VPN"}, "referrals": {"levels": ["10", "2.5"]}}
    ).model_dump(mode="json")
    loaded = load_stored(stored)
    assert isinstance(loaded, LoadedSettings)
    assert loaded.warnings == ()
    assert loaded.settings.brand.name == "Example VPN"
    assert loaded.settings.referrals.levels == [Decimal(10), Decimal("2.5")]
    assert load_stored({}) == LoadedSettings(ShopSettings())


def test_value_valid_under_old_schema_becomes_default_after_schema_change():
    # Old installs allowed a trial of up to 36 500 days and had a support link of their own.
    loaded = load_stored(
        {
            "brand": {"name": "Example VPN"},
            "trial": {"days": 400},
            "support": {"url": "https://help.example/chat"},
        }
    )
    assert loaded.settings.trial.days == 3
    assert loaded.settings.brand.name == "Example VPN"
    assert loaded.warnings == (
        FieldError("support.url", "unknown", "Настройка больше не используется."),
        FieldError("trial.days", "out_of_range", "Пробный период: от 0 до 365 дней. 0 выключает."),
    )


def test_only_invalid_fields_fall_back():
    loaded = load_stored(
        {
            "appearance": {"timezone": "Mars/Base", "custom_emoji": False},
            "reminders": {"hours_before": [0, 24]},
            "documents": {"refund_hours": 48, "clients": ["x" * 41]},
            "brand": "not a group",
        }
    )
    settings = loaded.settings
    assert settings.appearance.timezone == "Europe/Moscow"
    assert settings.appearance.custom_emoji is False
    assert settings.reminders.hours_before == [72, 24]
    assert settings.documents.refund_hours == 48
    assert settings.documents.clients == []
    assert codes(loaded) == {
        ("appearance.timezone", "timezone"),
        ("reminders.hours_before.0", "out_of_range"),
        ("documents.clients.0", "text_too_long"),
        ("brand", "model_type"),
    }


def test_bad_text_override_drops_only_that_text():
    loaded = load_stored(
        {
            "texts": {
                "overrides": {
                    "about": "<script>alert(1)</script>",
                    "paysupport": "Пишите в Example VPN: {link}.",
                }
            }
        }
    )
    assert loaded.settings.texts.overrides == {"paysupport": "Пишите в Example VPN: {link}."}
    assert codes(loaded) == {("texts.overrides.about", "text_override")}


def test_cross_field_rules_turn_the_dependent_flag_off():
    loaded = load_stored(
        {
            "channel": {"required": True},
            "payments": {"stars_enabled": True},
            "referrals": {"withdrawal": {"enabled": True}},
        }
    )
    settings = loaded.settings
    assert settings.channel.required is False
    assert settings.payments.stars_enabled is False
    assert settings.referrals.withdrawal.enabled is False
    assert codes(loaded) == {
        ("channel.required", "required"),
        ("payments.stars_rate", "required"),
        ("referrals.withdrawal.methods", "required"),
    }


def test_required_channel_with_a_private_link_keeps_the_link():
    loaded = load_stored({"channel": {"required": True, "url": "https://news.example/vpn"}})
    assert loaded.settings.channel.url == "https://news.example/vpn"
    assert loaded.settings.channel.required is False
    assert codes(loaded) == {("channel.url", "channel_not_public")}


def test_rules_after_field_errors_are_fixed_in_later_passes():
    # The rate is invalid, so the stars rule only fires after the rate falls back to None.
    loaded = load_stored({"payments": {"stars_enabled": True, "stars_rate": "0"}})
    assert loaded.settings.payments.stars_enabled is False
    assert loaded.settings.payments.stars_rate is None
    assert codes(loaded) == {
        ("payments.stars_rate", "out_of_range"),
        ("payments.stars_rate", "required"),
    }


def test_levels_with_zero_first_level_fall_back_to_default():
    loaded = load_stored({"referrals": {"levels": [0, 5], "welcome_percent": "7.5"}})
    assert loaded.settings.referrals.levels == [Decimal(10)]
    assert loaded.settings.referrals.welcome_percent == Decimal("7.5")
    assert codes(loaded) == {("referrals.levels", "levels_first_zero")}


def test_version_key():
    assert load_stored({"version": 1}).warnings == ()
    loaded = load_stored({"version": 2, "trial": {"days": 7}})
    assert loaded.settings.trial.days == 7
    assert codes(loaded) == {("version", "version_unknown")}


def test_dotted_keys_and_non_mapping_input():
    assert load_stored({"trial.days": 5}).settings.trial.days == 5
    assert load_stored(None).settings == ShopSettings()


def test_load_stored_does_not_change_the_input():
    raw = {
        "trial": {"days": -5},
        "texts": {"overrides": {"paysupport": "<script>x</script>", "about": "ok"}},
    }
    snapshot = copy.deepcopy(raw)
    first = load_stored(raw)
    assert raw == snapshot
    assert load_stored(raw).warnings == first.warnings
