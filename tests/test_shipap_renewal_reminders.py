"""Reminder schedule, text and Telegram presentation without network or database (shipap 00705c1)."""

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from vless_shopbot_core.bot.info import percent_text
from vless_shopbot_core.look import moment_in, rub
from vless_shopbot_infrastructure import renewal_reminders
from vless_shopbot_infrastructure.notifications import NotificationService
from vless_shopbot_infrastructure.renewal_reminders import (
    DEFAULT_HOURS_BEFORE,
    dedupe_key,
    reminder_content,
    reminder_schedule,
    reminder_stage,
    reminder_window,
    stage_is_current,
)

MOMENT = datetime(2026, 11, 11, 9, 0, tzinfo=UTC)
QUOTE = {"period_days": 30, "total": "1212.50", "currency": "RUB"}


@pytest.fixture(autouse=True)
def fresh_warnings(monkeypatch):
    monkeypatch.setattr(renewal_reminders, "_last_invalid", [])


def test_default_schedule_is_three_days_and_one_day_before_the_end():
    assert DEFAULT_HOURS_BEFORE == (72, 24)
    assert reminder_schedule(None) == (72, 24)
    assert reminder_schedule({"hours_before": [24, 72]}) == (72, 24)
    assert reminder_schedule({"hours_before": [6, 720, 48]}) == (720, 48, 6)
    assert reminder_window((72, 24)) == timedelta(hours=72)


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"hours_before": []},
        {"hours_before": [0]},
        {"hours_before": [721]},
        {"hours_before": [-1, 24]},
        {"hours_before": [24, 24]},
        {"hours_before": [1.5]},
        {"hours_before": ["24"]},
        {"hours_before": [True]},
        {"hours_before": list(range(1, 12))},
        {"hours_before": 24},
        [72, 24],
        "72,24",
    ],
)
def test_invalid_schedule_falls_back_to_the_default_and_warns_once(value, caplog):
    with caplog.at_level(logging.WARNING, logger="vless_shopbot_infrastructure.renewal_reminders"):
        assert reminder_schedule(value) == DEFAULT_HOURS_BEFORE
        assert reminder_schedule(value) == DEFAULT_HOURS_BEFORE
    assert [record.levelno for record in caplog.records] == [logging.WARNING]


def test_ten_distinct_stages_are_the_limit():
    assert reminder_schedule({"hours_before": list(range(1, 11))}) == tuple(range(10, 0, -1))


@pytest.mark.parametrize(
    "hours,stage",
    [
        (73, None),
        (72, "3d"),
        (25, "3d"),
        (24, "1d"),
        (0.1, "1d"),
        (0, "expired"),
        (-23, "expired"),
        (-25, None),
    ],
)
def test_default_stages_keep_the_historical_names(hours, stage):
    assert reminder_stage((72, 24), hours * 3600) == stage


@pytest.mark.parametrize(
    "hours,stage",
    [
        (97, None),
        (96, "4d"),
        (37, "4d"),
        (36, "36h"),
        (7, "36h"),
        (6, "6h"),
        (1, "6h"),
        (-1, "expired"),
    ],
)
def test_custom_stages(hours, stage):
    assert reminder_stage((96, 36, 6), hours * 3600) == stage


def test_queued_reminders_stay_current_only_in_their_stage():
    assert stage_is_current((72, 24), "1d", 20 * 3600)
    assert not stage_is_current((72, 24), "3d", 20 * 3600)
    assert stage_is_current((72, 24), "expired", -3600)
    assert not stage_is_current((72, 24), "expired", -25 * 3600)
    assert stage_is_current((96,), "4d", 90 * 3600)
    assert not stage_is_current((72, 24), "4d", 90 * 3600)


def test_dedupe_key_restarts_every_stage_for_a_new_term():
    first = dedupe_key("sub_1", MOMENT, "1d")
    assert first == "expiry:sub_1:" + MOMENT.isoformat() + ":1d"
    assert dedupe_key("sub_1", MOMENT + timedelta(days=30), "1d") != first


def test_reminder_text_names_tariff_date_and_price():
    title, body = reminder_content(
        product_name="Универсальный",
        expiry=MOMENT + timedelta(hours=40),
        moment=MOMENT,
        quote=QUOTE,
    )
    assert title == "Срок подписки заканчивается"
    assert body == (
        "Тариф: Универсальный\n\n"
        "Продлите подписку до 13.11.2026 04:00 МСК, чтобы не потерять доступ к VPN.\n\n"
        "Продление на 30 дней: 1 212,50 ₽."
    )


def test_text_names_only_the_discount_the_quote_applied():
    _, applied = reminder_content(
        product_name="X",
        expiry=MOMENT + timedelta(hours=5),
        moment=MOMENT,
        quote=QUOTE,
        applied_percent=Decimal("10"),
    )
    assert applied.endswith(
        "\n\nСейчас скидка на продление: 10%.\nПродление на 30 дней: 1 212,50 ₽ со скидкой."
    )
    _, plain = reminder_content(
        product_name="X", expiry=MOMENT + timedelta(hours=5), moment=MOMENT, quote=QUOTE
    )
    assert "скидка" not in plain.lower()


def test_formats_match_the_core():
    # Reminders format money, percents and dates as the core bot's screens do
    # (vless_shopbot_core.look, bot.info); before row 3.8 this compared with the old bot.
    for total, kop in [("1212.5", 121250), ("0", 0), ("1234567.891", 123456789), ("99.00", 9900)]:
        assert renewal_reminders._money(total, "RUB") == rub(kop)
    # Payments are in rubles (spec 3.1); a foreign currency keeps its code, as before.
    assert renewal_reminders._money("1234567.891", "USD") == "1 234 567,89 USD"
    assert renewal_reminders._money("99.00", "EUR") == "99,00 EUR"
    for value in ("10", "7.5", "12.50"):
        assert renewal_reminders._format_percent(value) == percent_text(Decimal(value))
    for moment in (
        MOMENT,
        MOMENT + timedelta(hours=40, minutes=7),
        datetime(2026, 12, 31, 21, 30, tzinfo=UTC),
    ):
        assert renewal_reminders.moscow(moment) == moment_in("Europe/Moscow", moment)


@given(st.integers(min_value=0, max_value=10**12))
def test_reminder_money_is_the_core_rub(kop):
    assert renewal_reminders._money(str(Decimal(kop) / 100), "RUB") == rub(kop)


@given(
    st.datetimes(
        min_value=datetime(2015, 1, 1), max_value=datetime(2100, 1, 1), timezones=st.just(UTC)
    )
)
def test_reminder_dates_are_the_core_moscow_time(moment):
    # Moscow is UTC+3 without daylight saving since 26.10.2014.
    assert renewal_reminders.moscow(moment) == moment_in("Europe/Moscow", moment)


def test_price_is_optional():
    _, body = reminder_content(product_name="X", expiry=MOMENT + timedelta(hours=5), moment=MOMENT)
    assert "Продление на" not in body and body.startswith("Тариф: X\n\nПродлите подписку до")


def test_expired_text():
    title, body = reminder_content(
        product_name="X",
        expiry=MOMENT - timedelta(hours=1),
        moment=MOMENT,
        quote={**QUOTE, "period_days": 1},
    )
    assert title == "Подписка завершилась"
    assert "Срок подписки закончился 11.11.2026 11:00 МСК." in body
    assert body.endswith("Продление на 1 день: 1 212,50 ₽.")


@pytest.mark.parametrize(
    "count,text", [(1, "1 день"), (3, "3 дня"), (5, "5 дней"), (11, "11 дней"), (21, "21 день")]
)
def test_days_are_declined(count, text):
    assert renewal_reminders._days(count) == text


def test_no_em_dash_in_any_reminder_text():
    for moment_offset in (timedelta(hours=5), timedelta(hours=-5)):
        title, body = reminder_content(
            product_name="X",
            expiry=MOMENT + moment_offset,
            moment=MOMENT,
            quote=QUOTE,
            applied_percent=Decimal("5"),
        )
        assert "—" not in title + body


def presentation(body, icons=None):
    payload = {
        "kind": "subscription_expiry",
        "title": "Срок подписки заканчивается",
        "body": body,
        "nodes": [],
        "audience": "account",
        "actions": [
            {
                "label": "Продлить",
                "target": "/#subscriptions",
                "operation": "renew",
                "metadata": {"subscription_id": "sub_1"},
            }
        ],
    }
    return NotificationService._notice_presentation({"icons": icons or {}}, payload)


def test_telegram_presentation_uses_theme_emoji_bold_tariff_and_bot_renew_button():
    _, body = reminder_content(
        product_name="Тариф А",
        expiry=MOMENT + timedelta(hours=5),
        moment=MOMENT,
        quote=QUOTE,
        applied_percent=Decimal("10"),
    )
    icons = {
        key: {"fallback": "•", "custom_emoji_id": str(index + 5000000000000000000)}
        for index, key in enumerate(
            ["quote_expiry", "subscription", "renew", "quote_discount", "quote_price"]
        )
    }
    payload = presentation(body, icons)
    assert payload["telegram_only_nodes"] is True
    title_emoji = payload["title_nodes"][0]["children"][0]
    assert (
        title_emoji["label"] == "quote_expiry"
        and title_emoji["id"] == icons["quote_expiry"]["custom_emoji_id"]
    )
    used = {node.get("label") for node in payload["nodes"] if node["type"] == "emoji"}
    assert {"subscription", "quote_expiry", "quote_discount", "quote_price"} <= used
    assert {"type": "bold", "children": [{"type": "text", "text": "Тариф А"}]} in payload["nodes"]
    assert sum(node["type"] == "br" for node in payload["nodes"]) == 5
    assert not any(node.get("text") == "" for node in payload["nodes"])
    assert NotificationService._renewal_buttons(payload) == [
        [
            {
                "text": "Продлить подписку",
                "callback_data": "notice:renew:sub_1",
                "icon_custom_emoji_id": icons["renew"]["custom_emoji_id"],
            }
        ]
    ]


def test_renew_button_rejects_unsafe_subscription_ids_and_other_kinds():
    payload = presentation("Тариф: X")
    payload["actions"][0]["metadata"]["subscription_id"] = "bad id:with:colons"
    assert NotificationService._renewal_buttons(payload) == []
    other = presentation("Тариф: X") | {"kind": "sale"}
    assert NotificationService._renewal_buttons(other) == []
    staff = presentation("Тариф: X") | {"audience": "staff"}
    assert NotificationService._renewal_buttons(staff) == []
    fallback = NotificationService._renewal_buttons(presentation("Тариф: X"))
    assert (
        fallback[0][0]["text"] == "🔄 Продлить подписку"
        and "icon_custom_emoji_id" not in fallback[0][0]
    )
