"""Settings schema: defaults, every validator and the error messages (plan 5.2, 5.6, spec 8.4)."""

import re
from decimal import Decimal
from typing import get_args
from uuid import UUID

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import SecretStr, ValidationError

from vless_shopbot_core.models import FieldError, PayoutMethod
from vless_shopbot_core.settings import (
    BalanceSettings,
    InstallSettings,
    ReferralSettings,
    ShopSettings,
    StandaloneSettings,
    WithdrawalMinimums,
    field_errors,
    leaves,
)

TOKEN = "7012345678:" + "A" * 35
UUID_1 = "3f2b1c4d-1234-4abc-9def-0123456789ab"
UUID_2 = "0b6f0e1a-5678-4def-8abc-ba9876543210"


def errors_of(model, data):
    with pytest.raises(ValidationError) as caught:
        model.model_validate(data)
    return field_errors(caught.value)


def only_error(model, data):
    (error,) = errors_of(model, data)
    return error


def paths(model, data):
    return {error.path for error in errors_of(model, data)}


# Defaults


def test_shop_defaults_follow_spec_and_old_installs():
    shop = ShopSettings()
    assert shop.version == 1
    assert shop.brand.name == ""
    assert shop.trial.days == 3
    assert shop.reminders.hours_before == [72, 24]
    assert shop.referrals.enabled is True
    assert shop.referrals.levels == [Decimal(10)]
    assert shop.referrals.welcome_percent == Decimal(5)
    assert shop.referrals.cap == Decimal(100)
    assert shop.referrals.bonus_cap == Decimal(100)
    assert shop.referrals.withdrawal.enabled is False
    assert shop.referrals.withdrawal.methods == []
    assert shop.referrals.withdrawal.min_kop.model_dump() == dict.fromkeys(
        get_args(PayoutMethod), 10_000
    )
    assert shop.balance.enabled is False
    assert shop.menu.show_expiry is True
    assert shop.documents.refund_hours == 24
    assert shop.documents.clients == []  # empty: taken from the subscription page config
    assert shop.support.extra_contact is None
    assert shop.payments.stars_enabled is False
    assert shop.payments.stars_rate is None
    assert shop.payments.ask_receipt_email is True
    assert shop.channel.required is False
    assert shop.appearance.timezone == "Europe/Moscow"
    assert shop.appearance.custom_emoji is True


def test_install_defaults_allow_partial_wizard_saves():
    install = InstallSettings()
    assert install.telegram.token is None
    assert install.telegram.admin_ids == []
    assert install.telegram.updates == "webhook"
    assert install.merchant.cryptobot.environment == "mainnet"
    assert install.web_login.login == "admin"
    assert install.maintenance is False


def test_support_has_no_own_link_only_an_extra_contact():
    assert set(ShopSettings.model_fields["support"].annotation.model_fields) == {"extra_contact"}
    assert only_error(ShopSettings, {"support": {"url": "https://help.example"}}).code == (
        "extra_forbidden"
    )


def test_group_classes_do_not_reuse_port_names():
    from vless_shopbot_core import ports

    assert BalanceSettings.__name__ not in ports.__all__
    assert ReferralSettings.__name__ not in ports.__all__


def test_withdrawal_minimums_cover_every_payout_method():
    assert tuple(WithdrawalMinimums.model_fields) == get_args(PayoutMethod)
    assert WithdrawalMinimums(ton=50_000).for_method("ton") == 50_000


def test_schema_is_strict_and_frozen():
    assert paths(ShopSettings, {"brand": {"name": "Example VPN", "slogan": "x"}}) == {
        "brand.slogan"
    }
    assert paths(ShopSettings, {"version": 2}) == {"version"}
    with pytest.raises(ValidationError):
        ShopSettings().trial.days = 5


def test_shop_settings_round_trip_through_json():
    shop = ShopSettings.model_validate(
        {
            "brand": {"name": "Example VPN"},
            "referrals": {"levels": ["10", "2.5", "1"], "withdrawal": {"methods": ["sbp"]}},
            "payments": {"stars_rate": "1.3", "stars_enabled": True},
        }
    )
    assert ShopSettings.model_validate_json(shop.model_dump_json()) == shop


# Brand, links, channel


def test_brand_name_limits():
    assert ShopSettings.model_validate({"brand": {"name": "  Example VPN  "}}).brand.name == (
        "Example VPN"
    )
    assert only_error(ShopSettings, {"brand": {"name": "x" * 101}}).code == "text_too_long"
    assert only_error(ShopSettings, {"brand": {"name": "Example\nVPN"}}).code == "control_chars"


@pytest.mark.parametrize(
    "url",
    ["ftp://files.example", "t.me/example_vpn", "https://user@help.example/", "https://", "x y"],
)
def test_links_need_http_or_https(url):
    error = only_error(ShopSettings, {"support": {"extra_contact": url}})
    assert error == FieldError(
        "support.extra_contact",
        "url",
        "Нужна ссылка с http:// или https://, например https://t.me/example_vpn_help.",
    )


def test_empty_link_is_none_and_old_http_links_stay_valid():
    shop = ShopSettings.model_validate(
        {
            "support": {"extra_contact": "https://help.example/chat"},
            "instructions": {"android": "http://docs.example/android", "ios": ""},
        }
    )
    assert (
        ShopSettings.model_validate({"support": {"extra_contact": "  "}}).support.extra_contact
        is None
    )
    assert shop.support.extra_contact == "https://help.example/chat"
    assert shop.instructions.android == "http://docs.example/android"
    assert shop.instructions.ios is None


def test_required_channel_needs_a_link():
    error = only_error(ShopSettings, {"channel": {"required": True}})
    assert error.path == "channel.required"
    assert error.code == "required"
    assert "канал не указан" in error.message


def test_required_channel_needs_a_public_tme_channel():
    error = only_error(
        ShopSettings, {"channel": {"required": True, "url": "https://news.example/vpn"}}
    )
    assert (error.path, error.code) == ("channel.url", "channel_not_public")
    # Not required: any http(s) link is fine, as before.
    assert ShopSettings.model_validate({"channel": {"url": "https://news.example/vpn"}})
    ok = ShopSettings.model_validate(
        {"channel": {"required": True, "url": "https://t.me/example_vpn"}}
    )
    assert ok.channel.required


# Trial, reminders, documents, appearance


@pytest.mark.parametrize(("days", "valid"), [(0, True), (365, True), (366, False), (-1, False)])
def test_trial_days(days, valid):
    data = {"trial": {"days": days}}
    if valid:
        assert ShopSettings.model_validate(data).trial.days == days
    else:
        assert only_error(ShopSettings, data) == FieldError(
            "trial.days", "out_of_range", "Пробный период: от 0 до 365 дней. 0 выключает."
        )


def test_trial_days_must_be_whole():
    assert only_error(ShopSettings, {"trial": {"days": "3.5"}}).message == "Нужно целое число."


def test_reminders_are_split_sorted_and_deduplicated():
    shop = ShopSettings.model_validate({"reminders": {"hours_before": "24, 72 24"}})
    assert shop.reminders.hours_before == [72, 24]
    assert (
        ShopSettings.model_validate({"reminders": {"hours_before": []}}).reminders.hours_before
        == []
    )
    assert only_error(ShopSettings, {"reminders": {"hours_before": [0]}}).path == (
        "reminders.hours_before.0"
    )
    assert only_error(ShopSettings, {"reminders": {"hours_before": [721]}}).code == "out_of_range"
    too_many = only_error(ShopSettings, {"reminders": {"hours_before": [1, 2, 3, 4, 5, 6]}})
    assert too_many.code == "too_many_items"


def test_documents_settings():
    shop = ShopSettings.model_validate(
        {"documents": {"refund_hours": 48, "clients": "Happ, v2RayTun\nHapp"}}
    )
    assert shop.documents.refund_hours == 48
    assert shop.documents.clients == ["Happ", "v2RayTun"]
    assert only_error(ShopSettings, {"documents": {"refund_hours": 0}}).path == (
        "documents.refund_hours"
    )
    assert only_error(ShopSettings, {"documents": {"refund_hours": 721}}).code == "out_of_range"
    assert only_error(ShopSettings, {"documents": {"clients": list("abcdef")}}).code == (
        "too_many_items"
    )
    assert only_error(ShopSettings, {"documents": {"clients": ["x" * 41]}}).code == "text_too_long"


def test_timezone_must_exist():
    assert ShopSettings.model_validate({"appearance": {"timezone": "Asia/Almaty"}})
    assert only_error(ShopSettings, {"appearance": {"timezone": "Mars/Base"}}).code == "timezone"


def test_text_overrides():
    template = "Пишите в <b>Example VPN</b>: {link}.\nОтветим."
    shop = ShopSettings.model_validate({"texts": {"overrides": {"paysupport": template}}})
    assert shop.texts.overrides["paysupport"] == template
    assert only_error(ShopSettings, {"texts": {"overrides": {"Bad-Key": "x"}}}).code == "text_key"
    long = only_error(ShopSettings, {"texts": {"overrides": {"about": "x" * 4097}}})
    assert (long.path, long.code) == ("texts.overrides.about", "text_too_long")
    control = only_error(ShopSettings, {"texts": {"overrides": {"about": "a\x00b"}}})
    assert control.code == "control_chars"


def test_text_overrides_are_checked_by_the_catalog():
    errors = errors_of(
        ShopSettings,
        {
            "texts": {
                "overrides": {
                    "about": "<script>alert(1)</script>",
                    "no_such_text": "Example VPN",
                    "button_support": "x" * 500,
                    "paysupport": "Пишите нам.",
                }
            }
        },
    )
    assert {(e.path, e.code) for e in errors} == {
        ("texts.overrides.about", "text_override"),
        ("texts.overrides.no_such_text", "text_override"),
        ("texts.overrides.button_support", "text_override"),
        ("texts.overrides.paysupport", "text_override"),
    }
    by_path = {e.path: e.message for e in errors}
    assert "<script>" in by_path["texts.overrides.about"]
    assert by_path["texts.overrides.no_such_text"] == "Такого текста нет."
    assert "64" in by_path["texts.overrides.button_support"]
    assert all(message[0].isupper() for message in by_path.values())


# Payments


def test_stars_need_a_rate():
    error = only_error(ShopSettings, {"payments": {"stars_enabled": True}})
    assert error == FieldError(
        "payments.stars_rate",
        "required",
        "Укажите курс звёзд: без него оплату звёздами не включить.",
    )


@pytest.mark.parametrize(
    ("rate", "expected"),
    [("1,30", Decimal("1.30")), ("0.01", Decimal("0.01")), ("10 000", Decimal(10_000))],
)
def test_stars_rate_accepts_russian_input(rate, expected):
    shop = ShopSettings.model_validate({"payments": {"stars_rate": rate, "stars_enabled": True}})
    assert shop.payments.stars_rate == expected


@pytest.mark.parametrize(
    ("rate", "code"),
    [
        ("0", "out_of_range"),
        ("10000.01", "out_of_range"),
        ("1.1234567", "too_precise"),
        ("abc", "decimal_parsing"),
        ("NaN", "finite_number"),
    ],
)
def test_stars_rate_limits(rate, code):
    assert only_error(ShopSettings, {"payments": {"stars_rate": rate}}).code == code


@pytest.mark.parametrize(
    ("kop", "valid"), [(0, False), (1, True), (100, True), (1_000_000, True), (1_000_001, False)]
)
def test_min_payment_kop(kop, valid):
    assert ShopSettings().payments.min_payment_kop == 100  # spec 3.7
    data = {"payments": {"min_payment_kop": kop}}
    if valid:
        assert ShopSettings.model_validate(data).payments.min_payment_kop == kop
    else:
        error = only_error(ShopSettings, data)
        assert (error.path, error.code) == ("payments.min_payment_kop", "out_of_range")
    leaf = next(leaf for leaf in leaves(ShopSettings) if leaf.path == "payments.min_payment_kop")
    assert leaf.widget == "money" and not leaf.shown_in("hosted")  # a platform constant there


def test_merchant_methods_are_toggles_by_id():
    shop = ShopSettings.model_validate({"payments": {"methods": {"sbp": True, "card": False}}})
    assert shop.payments.methods == {"sbp": True, "card": False}
    assert only_error(ShopSettings, {"payments": {"methods": {"Bad Id": True}}}).code == (
        "method_id"
    )


# Referrals


def test_referral_percents_are_decimal():
    referrals = ShopSettings.model_validate(
        {"referrals": {"levels": [10, "2,5", 0.5], "welcome_percent": "7,5", "cap": 50}}
    ).referrals
    assert referrals.levels == [Decimal(10), Decimal("2.5"), Decimal("0.5")]
    assert all(type(level) is Decimal for level in referrals.levels)
    assert type(referrals.welcome_percent) is Decimal and referrals.welcome_percent == Decimal(
        "7.5"
    )
    assert type(referrals.cap) is Decimal and type(referrals.bonus_cap) is Decimal


def test_referral_levels_from_form_text():
    referrals = ShopSettings.model_validate({"referrals": {"levels": "10, 2,5; 1"}}).referrals
    assert referrals.levels == [Decimal(10), Decimal("2.5"), Decimal(1)]


@pytest.mark.parametrize("count", [1, 2, 3])
def test_one_to_three_levels(count):
    levels = [Decimal(5)] * count
    assert ShopSettings.model_validate({"referrals": {"levels": levels}}).referrals.levels == levels


@pytest.mark.parametrize("levels", [[], [1, 1, 1, 1]])
def test_levels_count_outside_one_to_three(levels):
    assert only_error(ShopSettings, {"referrals": {"levels": levels}}) == FieldError(
        "referrals.levels", "levels_count", "Уровней рефералки: от 1 до 3."
    )


def test_level_percent_range_and_sum():
    error = only_error(ShopSettings, {"referrals": {"levels": [10, 101]}})
    assert (error.path, error.code) == ("referrals.levels.1", "out_of_range")
    assert only_error(ShopSettings, {"referrals": {"levels": [-1]}}).code == "out_of_range"
    assert only_error(ShopSettings, {"referrals": {"levels": [60, 30, 11]}}).code == "levels_sum"
    assert ShopSettings.model_validate({"referrals": {"levels": [60, 30, 10]}})


@pytest.mark.parametrize(
    ("field", "value", "valid"),
    [
        ("welcome_percent", "0", True),
        ("welcome_percent", "99.9", True),
        ("welcome_percent", "100", False),
        ("cap", "100", True),
        ("cap", "100.1", False),
        ("bonus_cap", "0", True),
        ("bonus_cap", "-0.1", False),
    ],
)
def test_referral_percent_limits(field, value, valid):
    data = {"referrals": {field: value}}
    if valid:
        assert getattr(ShopSettings.model_validate(data).referrals, field) == Decimal(value)
    else:
        error = only_error(ShopSettings, data)
        assert (error.path, error.code) == (f"referrals.{field}", "out_of_range")


def test_withdrawal_needs_a_method():
    error = only_error(ShopSettings, {"referrals": {"withdrawal": {"enabled": True}}})
    assert error == FieldError(
        "referrals.withdrawal.methods", "required", "Выберите хотя бы один способ вывода."
    )


def test_withdrawal_methods_and_minimums():
    withdrawal = ShopSettings.model_validate(
        {
            "referrals": {
                "withdrawal": {
                    "enabled": True,
                    "methods": "sbp, ton sbp",
                    "min_kop": {"ton": 250_000},
                }
            }
        }
    ).referrals.withdrawal
    assert withdrawal.methods == ["sbp", "ton"]
    assert withdrawal.min_kop.for_method("sbp") == 10_000
    assert withdrawal.min_kop.for_method("ton") == 250_000
    unknown = only_error(ShopSettings, {"referrals": {"withdrawal": {"methods": ["paypal"]}}})
    assert (unknown.path, unknown.code) == ("referrals.withdrawal.methods.0", "literal_error")


@pytest.mark.parametrize(
    ("kop", "valid"), [(1, True), (3_650_000, True), (0, False), (3_650_001, False)]
)
def test_withdrawal_minimum_limits(kop, valid):
    data = {"referrals": {"withdrawal": {"min_kop": {"card": kop}}}}
    if valid:
        assert ShopSettings.model_validate(data).referrals.withdrawal.min_kop.card == kop
    else:
        assert only_error(ShopSettings, data) == FieldError(
            "referrals.withdrawal.min_kop.card",
            "out_of_range",
            "Минимум вывода: от 0,01 до 36 500 ₽.",
        )


# Install


def test_install_values_are_parsed():
    install = InstallSettings.model_validate(
        {
            "telegram": {"bot_code": "k7m2x9", "token": TOKEN, "admin_ids": "123456789, 42, 42"},
            "panel": {
                "url": "http://remnawave:3000",
                "token": "panel-token",
                "webhook_secret": "a" * 32,
                "subscription_hosts": "Sub.Example.com, sub.example.com",
                "node_uuids": f"{UUID_1},{UUID_2}",
                "external_squad": UUID_1,
            },
            "merchant": {"platega": {"merchant_id": UUID_2, "secret": "platega-secret"}},
            "support_bot": {"token": TOKEN, "group_id": "-1001234567890"},
        }
    )
    assert install.telegram.admin_ids == [123456789, 42]
    assert isinstance(install.telegram.token, SecretStr)
    assert install.telegram.token.get_secret_value() == TOKEN
    assert install.panel.subscription_hosts == ["sub.example.com"]
    assert install.panel.node_uuids == [UUID(UUID_1), UUID(UUID_2)]
    assert install.support_bot.group_id == -1001234567890


@pytest.mark.parametrize(
    ("data", "path", "code"),
    [
        ({"telegram": {"token": "123:short"}}, "telegram.token", "secret_format"),
        ({"telegram": {"bot_code": "ABCDEF"}}, "telegram.bot_code", "bot_code"),
        ({"telegram": {"bot_code": "aeiou1"}}, "telegram.bot_code", "bot_code"),
        # One rule with the start (review of 9223f0c): commas only, the whole value refused.
        ({"telegram": {"admin_ids": "0"}}, "telegram.admin_ids", "admin_ids"),
        ({"telegram": {"admin_ids": "1, x"}}, "telegram.admin_ids", "admin_ids"),
        ({"telegram": {"admin_ids": [0]}}, "telegram.admin_ids", "admin_ids"),
        ({"telegram": {"updates": "push"}}, "telegram.updates", "literal_error"),
        ({"panel": {"url": "panel.example"}}, "panel.url", "url"),
        ({"panel": {"token": "токен"}}, "panel.token", "secret_chars"),
        ({"panel": {"webhook_secret": "a" * 31}}, "panel.webhook_secret", "secret_format"),
        ({"panel": {"webhook_secret": "a" * 31 + "!"}}, "panel.webhook_secret", "secret_format"),
        (
            {"panel": {"subscription_hosts": "https://sub.example"}},
            "panel.subscription_hosts.0",
            "hostname",
        ),
        ({"panel": {"subscription_hosts": "a..example"}}, "panel.subscription_hosts.0", "hostname"),
        ({"panel": {"node_uuids": "nope"}}, "panel.node_uuids.0", "uuid_parsing"),
        ({"merchant": {"platega": {"merchant_id": UUID_1}}}, "merchant.platega.secret", "required"),
        ({"merchant": {"platega": {"secret": "s"}}}, "merchant.platega.merchant_id", "required"),
        ({"merchant": {"heleket": {"api_key": "k"}}}, "merchant.heleket.merchant_id", "required"),
        (
            {"merchant": {"heleket": {"merchant_id": UUID_1}}},
            "merchant.heleket.api_key",
            "required",
        ),
        (
            {"merchant": {"cryptobot": {"environment": "dev"}}},
            "merchant.cryptobot.environment",
            "literal_error",
        ),
        ({"support_bot": {"group_id": 5, "token": TOKEN}}, "support_bot.group_id", "group_id"),
        ({"support_bot": {"token": TOKEN}}, "support_bot.group_id", "required"),
        ({"support_bot": {"group_id": -5}}, "support_bot.token", "required"),
        ({"web_login": {"login": ""}}, "web_login.login", "string_too_short"),
        ({"web_login": {"password": "short"}}, "web_login.password", "password_short"),
    ],
)
def test_install_validators(data, path, code):
    error = only_error(InstallSettings, data)
    assert (error.path, error.code) == (path, code)


def test_secret_errors_never_contain_the_value():
    secret = "7012345678:leaked"
    with pytest.raises(ValidationError) as caught:
        InstallSettings.model_validate({"telegram": {"token": secret}})
    (error,) = field_errors(caught.value)
    assert secret not in repr(error)


# Messages


def _all_messages():
    data = [
        (ShopSettings, {"payments": {"stars_enabled": True}}),
        (ShopSettings, {"channel": {"required": True}}),
        (ShopSettings, {"referrals": {"levels": [], "withdrawal": {"enabled": True}}}),
        (ShopSettings, {"trial": {"days": "x"}, "brand": {"name": 5}, "zzz": 1}),
        (InstallSettings, {"telegram": {"token": "1", "updates": 3}, "panel": {"node_uuids": [1]}}),
    ]
    for model, values in data:
        yield from errors_of(model, values)


def test_messages_are_short_russian_sentences_without_em_dash():
    messages = [error.message for error in _all_messages()]
    hints = [(leaf.ui.label, leaf.ui.help) for leaf in leaves(StandaloneSettings)]
    for message in messages:
        assert re.search("[а-яё]", message, re.IGNORECASE), message
        assert message.endswith("."), message
    for text in [*messages, *(part for pair in hints for part in pair)]:
        assert "—" not in text, text


def test_every_message_has_a_stable_path():
    for error in _all_messages():
        assert error.path and not error.path.startswith(".") and "[" not in error.path


# One rule for the channel name (review of ce1de59, row 3.7)

_SAME = (
    "https://t.me/example_vpn",
    "https://t.me/example_vpn/",
    "https://t.me/example_vpn?utm_source=site",
    "https://t.me/example_vpn#pinned",
    "HTTPS://T.ME/example_vpn",
    "http://www.t.me/example_vpn",
    "https://telegram.me/example_vpn",
    "https://www.Telegram.me/example_vpn?x=1#y",
)
_NOT_PUBLIC = (
    "https://t.me/+AbCdEfGhIjK",
    "https://t.me/joinchat/AbCdEf",
    "https://t.me/s/example_vpn",
    "https://t.me/1example",
    "https://t.me/abc",
    "https://news.example/example_vpn",
    "https://t.me.example/example_vpn",
    "ftp://t.me/example_vpn",
    "https://user@t.me/example_vpn",
    "t.me/example_vpn",
    "",
)


@pytest.mark.parametrize("url", _SAME)
def test_a_channel_link_gives_its_name_whatever_the_case_query_or_fragment(url):
    from vless_shopbot_core.settings.validators import tme_channel

    assert tme_channel(url) == "example_vpn"
    settings = ShopSettings.model_validate({"channel": {"required": True, "url": url}})
    assert settings.channel.required


@pytest.mark.parametrize("url", _NOT_PUBLIC)
def test_a_link_without_a_public_channel_name_gives_none(url):
    from vless_shopbot_core.settings.validators import tme_channel

    assert tme_channel(url) is None


@given(
    name=st.from_regex(r"\A[A-Za-z][A-Za-z0-9_]{3,31}\Z"),
    host=st.sampled_from(["t.me", "www.t.me", "telegram.me", "www.telegram.me"]),
    upper=st.booleans(),
    tail=st.sampled_from(["", "/", "?utm=1", "/?a=b#c", "#x"]),
)
def test_the_name_survives_any_spelling_of_the_link(name, host, upper, tail):
    from vless_shopbot_core.settings.validators import tme_channel

    prefix = f"https://{host}/"
    assert tme_channel((prefix.upper() if upper else prefix) + name + tail) == name


# Admin IDs: commas only, each a positive number (review of 9223f0c, row 3.7)


@pytest.mark.parametrize("value", ["101 102", "101, -5", "101, 0", "101;102", "101, abc"])
def test_admin_ids_need_positive_numbers_separated_by_commas(value):
    error = only_error(InstallSettings, {"telegram": {"admin_ids": value}})
    assert error.path == "telegram.admin_ids"
    assert "через запятую" in error.message and value not in error.message


@pytest.mark.parametrize("value", ["101, 102", "101,102,101", [101, 102], " 101 , 102 "])
def test_admin_ids_with_commas_are_read(value):
    install = InstallSettings.model_validate({"telegram": {"admin_ids": value}})
    assert install.telegram.admin_ids == [101, 102]


def test_admin_id_items_keep_the_valid_ones_and_count_the_rest():
    from vless_shopbot_core.settings.validators import admin_id_items

    assert admin_id_items("101, abc, -5, 0, 102, 101, 1 2") == ((101, 102), 4)
    assert admin_id_items("") == ((), 0)
    assert admin_id_items(f"{2**63}") == ((), 1)


def test_admin_ids_with_leading_zeros_are_the_same_numbers():
    """Review of c251d61: the old start accepted `0101`; one rule keeps accepting it."""
    from vless_shopbot_core.settings.validators import admin_id_items

    assert admin_id_items("0101, 00102, 101") == ((101, 102), 0)
    assert admin_id_items("0, 00") == ((), 2)
    install = InstallSettings.model_validate({"telegram": {"admin_ids": "0101, 102"}})
    assert install.telegram.admin_ids == [101, 102]
