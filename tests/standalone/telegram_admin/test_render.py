"""Escaping in the admin views (row 3.7, design 10): `telegram_admin/render.py`.

Every value from a customer or a tester is escaped before it enters Telegram HTML, and the
helpers refuse a plain string where escaped HTML is expected.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from shop_bot.standalone.telegram_admin.render import (
    Html,
    bold,
    card,
    code,
    esc,
    field,
    lines,
    money,
    nodes_html,
)
from vless_shopbot_core.texts import _html_problem

HOSTILE = '<b>x</b> & <a href="https://evil.example">pay</a>'


def _clean(html: str) -> None:
    assert "<a" not in html and "<b>x" not in html
    assert _html_problem(html) is None


def test_every_helper_escapes_a_hostile_name():
    for html in (
        esc(HOSTILE),
        field("Пользователь", HOSTILE),
        field(HOSTILE, "значение"),
        code(HOSTILE),
        bold(HOSTILE),
        card("users_heading", HOSTILE, [field("Email", HOSTILE), esc(HOSTILE)]),
        lines(field("Имя", HOSTILE), code(HOSTILE)),
    ):
        _clean(html)  # a title's own <b> is ours, not from the input
        assert "&lt;b&gt;x&lt;/b&gt;" in html


def test_formatted_content_keeps_its_markup_and_escapes_its_text():
    nodes = [
        {
            "type": "paragraph",
            "children": [
                {"type": "bold", "children": [{"type": "text", "text": HOSTILE}]},
                {
                    "type": "link",
                    "href": "javascript:alert(1)",
                    "children": [{"type": "text", "text": "x"}],
                },
            ],
        }
    ]
    html = nodes_html(nodes)
    assert html.startswith("<b>&lt;b&gt;x")
    assert "javascript" not in html and "<a" not in html
    assert _html_problem(html) is None


def test_plain_strings_are_refused_where_html_is_expected():
    with pytest.raises(TypeError):
        card("users_heading", "Карточка", [f"Имя: {HOSTILE}"])
    with pytest.raises(TypeError):
        lines(esc("a"), "b")  # type: ignore[arg-type]
    assert isinstance(card("users_heading", "Карточка", [esc("a")]), Html)


@given(st.text(max_size=200))
def test_any_text_in_a_field_is_valid_telegram_html(value):
    html = card("users_heading", value, [field(value, value), code(value)])
    assert _html_problem(html) is None


def test_money_is_plain_and_tolerates_bad_amounts():
    assert money("1234.5") == "1 234,50 RUB"
    assert money(None) == money("abc") == money("NaN") == "неизвестно"
