"""Engine content: the owned Telegram HTML converter and renderers, the default help texts and
the typed custom-emoji flag (row 3.8).

Moved from tests/port_reference (test_catalog_description_content, test_presentation,
test_owner_ui_round4, test_production_emoji_runtime): they check `vless_shopbot_core.telegram_content`,
`vless_shopbot_infrastructure.service_content`, `Commerce.catalog` and `vless_shopbot_infrastructure.settings`,
which the theme seed and the notices keep using, and need no old bot. The rich-message lines are
dropped: rich messages are gone with the old bot's presenter.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from vless_shopbot_core import telegram_content
from vless_shopbot_core.content import validate_content
from vless_shopbot_core.telegram_content import render_classic, render_plain
from vless_shopbot_infrastructure import settings
from vless_shopbot_infrastructure.commerce import Commerce


def convert(value):
    return telegram_content.telegram_html_to_content(value)


def scrub_sunrise_env(monkeypatch):
    """Drop SUNRISE_* variables so pydantic Settings sees only the synthetic values given in the test."""
    for key in list(os.environ):
        if key.startswith("SUNRISE_"):
            monkeypatch.delenv(key)


# Owned catalog HTML (test_catalog_description_content)


@pytest.mark.parametrize("encoded", [False, True])
def test_owned_html_preserves_premium_bold_links_and_line_breaks(encoded):
    from html import escape

    raw = '<b>Тариф &amp; доступ</b>\n<tg-emoji emoji-id="9007199254740993">🌐</tg-emoji><br><a href="https://example.test/help">Помощь</a>'
    nodes = convert(escape(raw) if encoded else raw)
    validate_content(nodes)
    html = telegram_content.render_classic(nodes, custom_emoji=True)
    assert "<b>Тариф &amp; доступ</b>" in html
    assert '<tg-emoji emoji-id="9007199254740993">🌐</tg-emoji>' in html
    assert '<a href="https://example.test/help">Помощь</a>' in html
    plain = telegram_content.render_plain(nodes)
    assert "🌐\nПомощь" in plain
    assert "tg-emoji" not in telegram_content.render_classic(nodes, custom_emoji=False)


def test_paragraph_and_list_content_retains_readable_order():
    nodes = convert("<p>Главное</p><ul><li>Первое</li><li><b>Второе</b></li></ul>")
    assert telegram_content.render_plain(nodes) == "Главное\n\n• Первое\n• Второе"


@pytest.mark.parametrize("tag", ["ul", "ol"])
def test_stray_list_text_is_preserved_as_safe_plain_fallback(tag):
    raw = f"<{tag}>До<li>Пункт</li>После</{tag}>"
    nodes = convert(raw)
    assert nodes == [{"type": "text", "text": raw}]
    plain = telegram_content.render_plain(nodes)
    assert "До" in plain and "После" in plain and "Пункт" in plain
    rendered = telegram_content.render_classic(nodes, custom_emoji=True)
    assert f"<{tag}>" not in rendered
    assert f"&lt;{tag}&gt;" in rendered


@pytest.mark.parametrize("attribute", ["id", "emoji_id", "emoji-id"])
def test_legacy_emoji_attribute_and_mixed_escaped_markup_keep_exact_id(attribute):
    raw = f"<b>Описание</b> &lt;tg-emoji {attribute}=&quot;9007199254740993&quot;&gt;🌐&lt;/tg-emoji&gt;"
    rendered = telegram_content.render_classic(convert(raw), custom_emoji=True)
    assert "<b>Описание</b>" in rendered
    assert '<tg-emoji emoji-id="9007199254740993">🌐</tg-emoji>' in rendered


@pytest.mark.parametrize(
    "raw",
    [
        '<script>alert(1)</script><img src="https://example.test/image" onerror="bad()">',
        '<a href="javascript:bad()">Не ссылка</a>',
        '<tg-emoji emoji-id="123" onclick="bad()">🌐</tg-emoji>',
        '<tg-emoji emoji-id="123" emoji-id="456">🌐</tg-emoji>',
        "<b>Незакрытый текст",
    ],
)
def test_malformed_or_active_markup_never_reaches_telegram(raw):
    nodes = convert(raw)
    validate_content(nodes)
    html = telegram_content.render_classic(nodes, custom_emoji=True)
    assert "<script" not in html
    assert "<img" not in html
    assert 'href="javascript:' not in html
    assert "<tg-emoji" not in html
    assert "onclick=" not in html or "&lt;" in html


@pytest.mark.parametrize("raw", [None, 123, "x" * 4001])
def test_converter_rejects_non_string_or_unbounded_source(raw):
    with pytest.raises(ValueError):
        convert(raw)


def test_catalog_projection_preserves_separate_existing_intro_keys(monkeypatch):
    from vless_shopbot_infrastructure import commerce

    intro = {
        "faq": [],
        "how_to_connect": [],
        "catalog_description": "Отдельный каталог",
        "catalog_description_content": [{"type": "text", "text": "AST каталога"}],
    }

    @contextmanager
    def transaction():
        yield SimpleNamespace(scalars=lambda query: [])

    values = {"public_content": intro}
    target = SimpleNamespace(
        db=SimpleNamespace(transaction=transaction),
        _setting=lambda session, key, default: values.get(key, default),
        _payment_methods_in=lambda session: [],
        _help_center=lambda session: {},
        legal=SimpleNamespace(current=lambda session: {}),
        live=False,
        sandbox_payments=False,
        local_test=True,
        panel_provider=None,
    )
    monkeypatch.setattr(commerce, "product_dto", lambda product, periods: product)
    content = Commerce.catalog(target)["content"]
    assert content["catalog_description"] == intro["catalog_description"]
    assert content["catalog_description_content"] == intro["catalog_description_content"]


# Renderers of the semantic AST (test_presentation)


def test_semantic_content_escapes_names_and_keeps_emoji_string():
    nodes = [
        {"type": "heading", "children": [{"type": "text", "text": "<script>&"}]},
        {"type": "emoji", "id": "5368324170671202286", "fallback": "☀️", "label": "Солнце"},
        {
            "type": "link",
            "href": "javascript:alert(1)",
            "children": [{"type": "text", "text": "помощь"}],
        },
    ]
    html = render_classic(nodes, custom_emoji=True)
    assert "&lt;script&gt;&amp;" in html
    assert 'emoji-id="5368324170671202286"' in html
    assert "javascript:" not in html
    assert "tg-emoji" not in render_classic(nodes, custom_emoji=False)
    assert "<script>&" in render_plain(nodes)


def test_inline_formatting_preserves_spaces_around_bold_labels():
    nodes = [
        {
            "type": "paragraph",
            "children": [
                {"type": "text", "text": "👛 "},
                {"type": "bold", "children": [{"type": "text", "text": "Денежный остаток: "}]},
                {"type": "text", "text": "75,00 ₽"},
            ],
        }
    ]
    assert render_classic(nodes) == "👛 <b>Денежный остаток: </b>75,00 ₽"
    assert render_plain(nodes) == "👛 Денежный остаток: 75,00 ₽"


def test_owner_quote_renders_supported_format_and_plain_fallback():
    nodes = [
        {"type": "quote", "children": [{"type": "text", "text": "Не передавайте личную ссылку."}]}
    ]
    assert render_classic(nodes) == "<blockquote>Не передавайте личную ссылку.</blockquote>"
    assert render_plain(nodes) == "Не передавайте личную ссылку."


def test_semantic_inline_styles_breaks_and_ordered_lists_have_readable_fallback():
    nodes = [
        {"type": "underline", "children": [{"type": "text", "text": "<подчёркнуто>"}]},
        {"type": "br"},
        {"type": "code", "children": [{"type": "text", "text": "A&B"}]},
        {
            "type": "list",
            "ordered": True,
            "items": [[{"type": "text", "text": "Первый"}], [{"type": "text", "text": "Второй"}]],
        },
    ]
    classic = render_classic(nodes)
    assert "<u>&lt;подчёркнуто&gt;</u>\n<code>A&amp;B</code>" in classic
    assert "1. Первый\n2. Второй" in classic
    plain = render_plain(nodes)
    assert "<подчёркнуто>\nA&B" in plain
    assert "1. Первый\n2. Второй" in plain


# Default help texts (test_owner_ui_round4)


def test_shared_default_connection_fallback_omits_removed_notice_only():
    from vless_shopbot_infrastructure.service_content import CONNECTION_NOTICE, help_center

    content = help_center(None, {})
    assert CONNECTION_NOTICE not in content["connection_instructions"]
    assert "Откройте или скопируйте личную ссылку" in content["connection_instructions"]
    assert "Выберите локацию" in content["connection_instructions"]


# The typed custom-emoji flag (test_production_emoji_runtime)


def typed_config():
    return settings.Settings(
        _env_file=None,
        instance_config_path=None,
        runtime_mode="isolated",
        database_url="postgresql+psycopg://synthetic@127.0.0.1:55439/sunrise_test",
        secret_key="synthetic-emoji-runtime-key-1234567890",  # noqa: S106
    )


@pytest.mark.parametrize("flag", [None, "false", "true"])
def test_typed_verified_emoji_flag_remains_off_until_enabled(monkeypatch, flag):
    scrub_sunrise_env(monkeypatch)
    if flag is not None:
        monkeypatch.setenv("SUNRISE_TELEGRAM_CUSTOM_EMOJI_VERIFIED", flag)
    config = typed_config()
    assert config.telegram_custom_emoji_verified is (flag == "true")


@pytest.mark.parametrize("flag", ["unknown", "", "not-verified"])
def test_typed_emoji_flag_rejects_malformed_values(monkeypatch, flag):
    scrub_sunrise_env(monkeypatch)
    monkeypatch.setenv("SUNRISE_TELEGRAM_CUSTOM_EMOJI_VERIFIED", flag)
    with pytest.raises(ValueError):
        typed_config()
