"""The admin calendar (row 3.7): the port behaves as the shipap original, state in button data."""

from __future__ import annotations

from datetime import date

import pytest
from hypothesis import given
from hypothesis import strategies as st

from shop_bot.standalone.telegram_admin import calendar as new
from sunrise_bot import admin_calendar as old


def _old_keys(view):
    return [
        [
            (label, data.get("operation"), data.get("value"), data.get("semantic") == "success")
            for label, _, data in row
        ]
        for row in view.rows
        if row[0][1] == "admin_calendar_update"
    ]


def _new_keys(view):
    return [[(k.label, k.operation, k.value, k.selected) for k in row] for row in view.rows]


@given(
    st.integers(new.MIN_YEAR, new.MAX_YEAR),
    st.integers(1, 12),
    st.lists(st.integers(0, 60), max_size=12),
)
def test_the_port_matches_the_shipap_calendar_step_by_step(year, month, choices):
    """Any path of presses gives the same state, keys and text as `sunrise_bot.admin_calendar`."""
    a, b = old.CalendarState(year, month), new.CalendarState(year, month)
    for choice in choices:
        old_view, new_view = old.render_calendar(a), new.render_calendar(b)
        assert _new_keys(new_view) == _old_keys(old_view)
        assert new_view.body == old_view.body.replace("–", "-").replace(" — ", " - ")
        assert new_view.complete == (a.start is not None and a.end is not None)
        keys = [key for row in new_view.rows for key in row]
        key = keys[choice % len(keys)]
        a = old.transition(a, key.operation, key.value)
        b = new.transition(b, key.operation, key.value)
        assert new.state_from(new.state_data(b)) == b
        assert (b.year, b.month, b.start, b.end, b.view) == (
            a.year,
            a.month,
            a.start,
            a.end,
            a.view,
        )


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"y": 1899, "m": 1, "s": None, "e": None, "v": "days"},
        {"y": 2026, "m": 13, "s": None, "e": None, "v": "days"},
        {"y": 2026, "m": 1, "s": None, "e": "2026-01-02", "v": "days"},
        {"y": 2026, "m": 1, "s": "2026-01-03", "e": "2026-01-02", "v": "days"},
        {"y": 2026, "m": 1, "s": "x", "e": None, "v": "days"},
        {"y": "2026", "m": 1, "s": None, "e": None, "v": "days"},
        {"y": 2026, "m": 1, "s": None, "e": None, "v": "weeks"},
    ],
)
def test_a_malformed_state_is_refused(data):
    with pytest.raises(ValueError):
        new.state_from(data)


def test_a_complete_range_is_complete():
    state = new.CalendarState(2026, 1, date(2026, 1, 2), date(2026, 1, 5))
    assert new.render_calendar(state).complete
    assert not new.render_calendar(new.CalendarState(2026, 1, date(2026, 1, 2))).complete
