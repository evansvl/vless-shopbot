"""Dates, day counts and money as the customer sees them (vless_shopbot_core.look).

The day-count cases come from the old bot's `remaining_days` tests (row 3.8); the core keeps its
words: «истекла» at the end, «меньше суток» within a day, then whole days with the verb agreeing.
"""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st

from vless_shopbot_core.look import days_left, moment_in, plural, rub

NOW = datetime(2026, 10, 13, tzinfo=UTC)


@pytest.mark.parametrize(
    "left,text",
    [
        (timedelta(hours=-1), "истекла"),
        (timedelta(0), "истекла"),
        (timedelta(seconds=1), "меньше суток"),
        (timedelta(hours=3), "меньше суток"),
        (timedelta(hours=24) - timedelta(seconds=1), "меньше суток"),
        (timedelta(hours=24), "остался 1 день"),
        (timedelta(days=1, hours=1), "остался 1 день"),
        (timedelta(hours=48), "осталось 2 дня"),
        (timedelta(days=3, hours=1), "осталось 3 дня"),
        (timedelta(hours=120), "осталось 5 дней"),
        (timedelta(days=11, hours=1), "осталось 11 дней"),
        (timedelta(days=12), "осталось 12 дней"),
        (timedelta(hours=504), "остался 21 день"),
        (timedelta(days=22), "осталось 22 дня"),
        (timedelta(days=101), "остался 101 день"),
        (timedelta(days=111), "осталось 111 дней"),
    ],
)
def test_days_left_words(left, text):
    assert days_left(NOW, NOW + left) == text


def test_days_left_counts_whole_days_across_time_zones():
    local_now = NOW.astimezone(ZoneInfo("Europe/Moscow"))
    assert days_left(local_now, NOW + timedelta(days=2, hours=23)) == "осталось 2 дня"


@given(st.integers(min_value=1, max_value=100_000))
def test_days_left_is_the_whole_day_count_with_its_form(days):
    text = days_left(NOW, NOW + timedelta(days=days, seconds=1))
    form = plural(days, ("день", "дня", "дней"))
    verb = "остался" if form == "день" else "осталось"
    assert text == f"{verb} {days} {form}"


@pytest.mark.parametrize(
    "n,form",
    [(1, "день"), (2, "дня"), (4, "дня"), (5, "дней"), (11, "дней"), (12, "дней"), (14, "дней")]
    + [(21, "день"), (22, "дня"), (25, "дней"), (111, "дней"), (112, "дней"), (121, "день")],
)
def test_plural_forms(n, form):
    assert plural(n, ("день", "дня", "дней")) == form


def test_moment_in_moscow_and_another_zone():
    moment = datetime(2026, 12, 31, 21, 30, tzinfo=UTC)
    assert moment_in("Europe/Moscow", moment) == "01.01.2027 00:30 МСК"
    assert moment_in("Asia/Yekaterinburg", moment) == "01.01.2027 02:30 +05"


@pytest.mark.parametrize(
    "kop,text",
    [(0, "0,00 ₽"), (5, "0,05 ₽"), (121250, "1 212,50 ₽"), (123456789, "1 234 567,89 ₽")]
    + [(-9900, "-99,00 ₽")],
)
def test_rub(kop, text):
    assert rub(kop) == text
