"""The period calendar of the Telegram admin, case by case (telegram_admin/calendar.py).

The cases of shipap's tests/bot/test_admin_calendar.py (cbcea3b, tests/port_reference until row
3.8), run on the port. Adapted: keys are `Key` (label, operation, value, selected) instead of
(label, action, data); a finished range is `view.complete` instead of an «apply» key; icons are
the admin's own names from telegram_admin/texts.py.
"""

from datetime import UTC, date, datetime

import pytest

from shop_bot.standalone.telegram_admin.calendar import CalendarState, render_calendar, transition
from shop_bot.standalone.telegram_admin.texts import ICONS


def keys(state, operation):
    return [key for row in render_calendar(state).rows for key in row if key.operation == operation]


def selected_days(state):
    return [key.value for key in keys(state, "select_day") if key.selected]


def test_current_month_uses_moscow_date_at_utc_month_boundary():
    state = CalendarState.current(datetime(2026, 9, 30, 22, 30, tzinfo=UTC))
    assert (state.year, state.month, state.view) == (2026, 10, "days")


def test_current_month_rejects_naive_clock():
    with pytest.raises(ValueError, match="часовой пояс"):
        CalendarState.current(datetime(2026, 10, 8))


def test_two_dates_include_every_day_and_swap_backwards_selection():
    state = transition(CalendarState(2024, 2), "select_day", "2024-02-29")
    state = transition(state, "select_day", "2024-02-26")
    assert (state.start, state.end) == (date(2024, 2, 26), date(2024, 2, 29))
    assert selected_days(state) == ["2024-02-26", "2024-02-27", "2024-02-28", "2024-02-29"]
    assert render_calendar(state).complete


def test_single_date_requires_second_click_even_when_same_day():
    state = transition(CalendarState(2026, 10), "select_day", "2026-10-08")
    assert state.end is None
    assert not render_calendar(state).complete
    state = transition(state, "select_day", "2026-10-08")
    assert (state.start, state.end) == (date(2026, 10, 8), date(2026, 10, 8))
    assert render_calendar(state).complete


def test_third_click_starts_new_range_and_clear_resets_selection():
    state = CalendarState(2026, 10, date(2026, 10, 1), date(2026, 10, 4))
    state = transition(state, "select_day", "2026-10-12")
    assert (state.start, state.end) == (date(2026, 10, 12), None)
    cleared = transition(state, "clear")
    assert (cleared.start, cleared.end, cleared.year, cleared.month) == (None, None, 2026, 10)


def test_month_navigation_preserves_cross_year_range():
    state = CalendarState(2024, 12, date(2024, 12, 30), date(2025, 1, 2))
    state = transition(state, "next")
    assert (state.year, state.month, state.start, state.end) == (
        2025,
        1,
        date(2024, 12, 30),
        date(2025, 1, 2),
    )
    assert selected_days(state) == ["2025-01-01", "2025-01-02"]
    assert transition(state, "previous").month == 12


def test_month_selection_is_actionable_and_green_for_intersecting_span():
    state = transition(CalendarState(2026, 3, date(2026, 2, 28), date(2026, 4, 1)), "show_months")
    months = keys(state, "select_month")
    assert len(months) == 12
    assert [key.value for key in months if key.selected] == [2, 3, 4]
    april = transition(state, "select_month", 4)
    assert (april.year, april.month, april.view) == (2026, 4, "days")
    assert april.start == date(2026, 2, 28)


def test_year_selection_is_actionable_and_green_for_intersecting_span():
    state = transition(CalendarState(2026, 10, date(2025, 12, 31), date(2027, 1, 1)), "show_years")
    assert [key.value for key in keys(state, "select_year") if key.selected] == [2025, 2026, 2027]
    chosen = transition(state, "select_year", 2027)
    assert (chosen.year, chosen.month, chosen.view) == (2027, 10, "months")
    assert chosen.end == date(2027, 1, 1)


@pytest.mark.parametrize(
    "operation,view,expected",
    [
        ("next", "months", (2027, 2)),
        ("previous", "months", (2025, 2)),
        ("next", "years", (2038, 2)),
        ("previous", "years", (2014, 2)),
    ],
)
def test_month_year_views_have_year_and_page_navigation(operation, view, expected):
    state = transition(CalendarState(2026, 2, view=view), operation)
    assert (state.year, state.month) == expected
    assert state.view == view


@pytest.mark.parametrize(
    "year,has_leap_day", [(2024, True), (2025, False), (2000, True), (2100, False)]
)
def test_calendar_uses_real_leap_years(year, has_leap_day):
    values = [key.value for key in keys(CalendarState(year, 2), "select_day")]
    assert (f"{year}-02-29" in values) is has_leap_day
    assert len(values) == (29 if has_leap_day else 28)


def test_future_days_are_selectable_and_controls_have_unique_existing_icons():
    state = transition(CalendarState(2032, 6), "select_day", "2032-06-18")
    assert state.start == date(2032, 6, 18)
    controls = [
        key
        for row in render_calendar(state).rows
        for key in row
        if key.operation in {"previous", "next", "show_months", "show_years", "clear"}
    ]
    icons = [key.icon for key in controls]
    assert len(icons) == len(set(icons)) == 5
    assert all(icon in ICONS for icon in icons)


@pytest.mark.parametrize(
    "operation,value",
    [
        ("select_day", "2025-02-29"),
        ("select_day", "1800-01-01"),
        ("select_month", 13),
        ("select_year", 2200),
        ("unknown", None),
    ],
)
def test_invalid_transitions_are_rejected(operation, value):
    with pytest.raises(ValueError):
        transition(CalendarState(2026, 10), operation, value)


def test_navigation_stays_in_bounds():
    assert transition(CalendarState(1900, 1), "previous") == CalendarState(1900, 1)
    assert transition(CalendarState(2199, 12), "next") == CalendarState(2199, 12)
    assert transition(CalendarState(1900, 1, view="years"), "previous").year == 1900
    assert transition(CalendarState(2199, 1, view="years"), "next").year == 2199
