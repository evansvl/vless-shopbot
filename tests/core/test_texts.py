"""Bot text catalog: rendering, tenant overrides, escaping and today's screens (spec 8.4)."""

import json
import logging
import re
import string
from pathlib import Path

import pytest

from vless_shopbot_core.texts import (
    OLD_SETTING_KEYS,
    PLACEHOLDERS,
    SCREENS,
    TEXTS,
    Html,
    TextError,
    form_fields,
    html_escape,
    override_errors,
    placeholders_in,
    render,
    validate_override,
)

# The old bot's screens before row 3.8, frozen (stage0_snapshots/README.md): the catalog defaults
# must give today's wording, with the owner's renames below.
SNAPSHOTS = Path(__file__).resolve().parent / "stage0_snapshots"
STAGE0_LABELS = {
    "Принять",
    "Подписки",
    "Перевыпустить ссылку",
    "Подтвердить перевыпуск",
    "Telegram Stars",
}
"""Button labels the owner renamed (plan 10.14 item 6): the stage 0 snapshots keep the old ones."""
BRAND = "Example VPN"
LINKS = (
    '<a href="https://example.test/offer">Пользовательское соглашение</a>\n\n'
    '<a href="https://example.test/privacy">Политика конфиденциальности</a>'
)
# Existing wording with an em dash, kept as is; new texts must not use it.
EM_DASH_KEPT = {
    "welcome",
    "connect_choose_app",
    "web_login_prompt",
    "web_login_done",
    "faq_referral_terms",
}
# Placeholders the platform needs (spec 8.4).
SPEC_PLACEHOLDERS = {"brand", "n", "expires_at", "days_left", "link", "stars"}
SPEC_KEYS = {"claim_prompt", "pay_stars", "stars_invoice", "stars_refunded", "paysupport"}


def r(key, **params):
    return render(key, params)


def sample(text):
    return {name: f"<{name}&>" for name in text.placeholders}


# --- catalog shape


def test_catalog_has_spec_keys_and_placeholders():
    assert SPEC_KEYS <= set(TEXTS)
    assert SPEC_PLACEHOLDERS <= set(PLACEHOLDERS)
    assert len(TEXTS) > 200


@pytest.mark.parametrize("key", sorted(TEXTS))
def test_every_key_renders_with_its_declared_placeholders(key):
    text = TEXTS[key]
    assert text.screen in SCREENS
    used = placeholders_in(text.default)
    assert set(used) <= set(text.placeholders)
    assert set(text.required) <= set(used)
    rendered = render(key, sample(text))
    for name in used:
        expected = f"<{name}&>" if text.plain else f"&lt;{name}&amp;&gt;"
        assert expected in rendered
    assert "{" not in rendered.replace("{{", "")
    if text.default:
        assert validate_override(key, text.default) == text.default


def test_new_texts_have_no_em_dash():
    with_dash = {key for key, text in TEXTS.items() if "—" in text.default}
    assert with_dash == EM_DASH_KEPT


def test_buttons_are_short_single_lines():
    for text in TEXTS.values():
        if text.plain:
            assert "\n" not in text.default
            assert len(text.default) <= text.limit


def test_form_fields_cover_every_key_grouped_by_screen():
    fields = form_fields()
    assert [field["key"] for field in fields] == sorted(TEXTS, key=lambda k: _form_order(k))
    assert {field["key"] for field in fields} == set(TEXTS)
    screens = [field["screen"] for field in fields]
    assert screens == sorted(screens, key=list(SCREENS).index)
    paysupport = next(field for field in fields if field["key"] == "paysupport")
    assert paysupport["html"] is True
    assert paysupport["required"] == ["link"]
    assert {"name": "link", "description": "ссылка"} in paysupport["placeholders"]
    json.dumps(fields, ensure_ascii=False)


def _form_order(key):
    keys = list(TEXTS)
    return list(SCREENS).index(TEXTS[key].screen), keys.index(key)


# --- overrides


def test_override_replaces_the_default():
    overrides = {"menu_title": "<b>{brand}</b>: меню", "button_catalog": "Тарифы"}
    assert render("menu_title", {"brand": "A&B"}, overrides) == "<b>A&amp;B</b>: меню"
    assert render("button_catalog", overrides=overrides) == "Тарифы"
    assert render("button_profile", overrides=overrides) == "Профиль"


def test_override_may_use_a_declared_placeholder_the_default_does_not():
    overrides = {"button_subscriptions": "Мои подписки ({n})"}
    assert override_errors(overrides) == {}
    assert render("button_subscriptions", {"n": 2}, overrides) == "Мои подписки (2)"


def test_unknown_placeholder_is_rejected_with_allowed_list():
    with pytest.raises(TextError) as error:
        validate_override("menu_title", "Меню {brand} для {user}")
    assert error.value.key == "menu_title"
    assert error.value.message == "подстановка {user} здесь недоступна. Можно: {brand}."
    with pytest.raises(TextError, match="Можно: нет"):
        validate_override("catalog_title", "Тарифы {brand}")


@pytest.mark.parametrize(
    "template",
    [
        "Меню {brand",
        "Меню brand}",
        "Меню {brand:>10}",
        "Меню {brand!r}",
        "{brand.upper}",
        "{0}",
        "{}",
    ],
)
def test_malformed_placeholders_are_rejected(template):
    with pytest.raises(TextError) as error:
        validate_override("menu_title", template)
    assert "{brand}" in error.value.message


def test_doubled_braces_are_literal():
    assert validate_override("menu_title", "{{ {brand} }}")
    assert render("menu_title", {"brand": "X"}, {"menu_title": "{{ {brand} }}"}) == "{ X }"


def test_required_placeholder_cannot_be_removed():
    with pytest.raises(TextError, match=r"нужна подстановка \{link\}"):
        validate_override("paysupport", "Напишите в поддержку.")
    assert validate_override("paysupport", 'Возвраты: <a href="{link}">условия</a>.')


@pytest.mark.parametrize(
    ("template", "message"),
    [
        ("<div>Меню</div>", "тег <div> Telegram не поддерживает."),
        ("<b>Меню", "тег <b> не закрыт."),
        ("<b><i>Меню</b></i>", "закрывающий тег </b> без пары."),
        ("Меню </b>", "закрывающий тег </b> без пары."),
        ("<a>Меню</a>", "у тега <a> нет нужного атрибута href."),
        ('<span class="x">Меню</span>', "у тега <span> неверное значение атрибута class."),
        ("<span>Меню</span>", "у тега <span> нет нужного атрибута class."),
        ("Меню & тарифы", "знаки <, > и & пишите как &lt; &gt; &amp;."),
        ("Меню 1 < 2", "знаки <, > и & пишите как &lt; &gt; &amp;."),
        ("Меню &nbsp;", "&nbsp; Telegram не поддерживает. Используйте &lt; &gt; &amp; &quot;."),
        ("Меню<br/>", "тег <br/> Telegram не поддерживает."),
    ],
)
def test_override_html_must_be_telegram_html(template, message):
    with pytest.raises(TextError) as error:
        validate_override("catalog_title", template)
    assert error.value.message == message


def test_valid_telegram_html_is_accepted():
    template = (
        '<b>Меню</b> <i>и</i> <a href="https://t.me/x">ссылка</a> <code>1 &lt; 2 &amp; 3</code> '
        '<span class="tg-spoiler">s</span> <tg-spoiler>s</tg-spoiler> <blockquote>q</blockquote> '
        "&#128512;"
    )
    assert validate_override("catalog_title", template) == template


@pytest.mark.parametrize(
    ("template", "message"),
    [
        ("<a href=https://t.me/x>x</a>", "значение атрибута href у тега <a> возьмите в кавычки."),
        ("<a href>x</a>", "значение атрибута href у тега <a> возьмите в кавычки."),
        (
            '<a href="https://t.me/x" onclick="x()">x</a>',
            "у тега <a> не может быть атрибута onclick.",
        ),
        ('<b class="x">x</b>', "у тега <b> не может быть атрибута class."),
        ('<a href="https://a" href="https://b">x</a>', "у тега <a> не может быть атрибута href."),
        (
            '<tg-emoji emoji-id="abc">x</tg-emoji>',
            "у тега <tg-emoji> неверное значение атрибута emoji-id.",
        ),
        ('<code class="x">x</code>', "у тега <code> неверное значение атрибута class."),
    ],
)
def test_override_attributes_are_checked(template, message):
    with pytest.raises(TextError) as error:
        validate_override("catalog_title", template)
    assert error.value.message == message


@pytest.mark.parametrize(
    "href",
    ["javascript:alert(1)", "ftp://x", "//evil.test", "data:text/html,x", "{link", "mailto:a@b"],
)
def test_href_allows_only_web_tg_or_a_placeholder(href):
    with pytest.raises(TextError):
        validate_override("paysupport", f'<a href="{href}">x</a> <a href="{{link}}">y</a>')


@pytest.mark.parametrize("href", ["https://t.me/x", "http://localhost/x", "tg://resolve?domain=x"])
def test_href_accepts_web_and_tg_links(href):
    template = f"<a href=\"{href}\">x</a> <a href='{{link}}'>y</a>"
    assert validate_override("paysupport", template) == template


def test_code_language_and_emoji_attributes_are_accepted():
    template = (
        '<pre><code class="language-python">x</code></pre> <tg-emoji emoji-id="5368">x</tg-emoji>'
    )
    assert validate_override("catalog_title", template) == template


def test_invoice_title_and_description_fit_bot_api_limits():
    assert TEXTS["stars_invoice_title"].limit == 32
    assert TEXTS["stars_invoice_description"].limit == 255
    assert r("stars_invoice_title", brand=BRAND) == "Подписка Example VPN"
    title = r("stars_invoice_title", brand="Б" * 100)
    assert len(title) == 32
    assert title == "Подписка " + "Б" * 22 + "…"
    overrides = {"stars_invoice_title": "{brand} {brand}"}
    title = render("stars_invoice_title", {"brand": "В" * 100}, overrides)
    assert len(title) <= 32 and title.count("…") == 2
    description = r("stars_invoice_description", order="o" * 400)
    assert len(description) == 255 and description.endswith("…")
    with pytest.raises(TextError, match="длиннее 32"):
        validate_override("stars_invoice_title", "т" * 33)


def test_button_override_is_plain_single_line_and_short():
    assert validate_override("button_catalog", "Тарифы & цены <new>")
    with pytest.raises(TextError, match="в одну строку"):
        validate_override("button_catalog", "Тарифы\nи цены")
    with pytest.raises(TextError, match="длиннее 64"):
        validate_override("button_catalog", "т" * 65)


def test_empty_unknown_and_too_long_overrides():
    errors = override_errors(
        {"welcome": "  ", "nope": "x", "catalog_title": "т" * 4097, "faq_title": "Вопросы"}
    )
    assert errors == {
        "welcome": "текст пустой. Чтобы вернуть текст по умолчанию, удалите свой.",
        "nope": "такого текста нет.",
        "catalog_title": "текст длиннее 4096 символов.",
    }


def test_stale_override_falls_back_to_default(caplog):
    with caplog.at_level(logging.WARNING, logger="vless_shopbot_core.texts"):
        assert render("catalog_title", overrides={"catalog_title": "Тарифы {brand}"}) == (
            "Выберите тариф"
        )
    assert "catalog_title" in caplog.text


def test_render_rejects_missing_or_extra_params():
    with pytest.raises(TextError, match="нет \\['brand'\\]"):
        render("menu_title")
    with pytest.raises(TextError, match="лишние \\['user'\\]"):
        render("menu_title", {"brand": "X", "user": "u"})
    with pytest.raises(TextError, match="такого текста нет"):
        render("nope")


# --- escaping


def test_html_escape():
    assert (
        html_escape("<b>\"A\" & 'B'</b>") == "&lt;b&gt;&quot;A&quot; &amp; &#x27;B&#x27;&lt;/b&gt;"
    )
    assert html_escape(75) == "75"


def test_params_are_escaped_in_html_and_not_in_plain_texts():
    assert r("menu_title", brand="<i>VPN</i>") == "Меню &lt;i&gt;VPN&lt;/i&gt;"
    assert r("menu_title", brand=Html("<i>VPN</i>")) == "Меню <i>VPN</i>"
    assert r("button_revoke", device="<Телефон & Ко>") == "Отключить: <Телефон & Ко>"
    link = 'https://example.test/refund?a=1&b="2"'
    assert 'href="https://example.test/refund?a=1&amp;b=&quot;2&quot;"' in r(
        "paysupport", link=link, brand=BRAND
    )


# --- today's screens (tests/snapshots): catalog wording matches what the bot sends


def snapshot(name):
    return json.loads((SNAPSHOTS / f"{name}.json").read_text(encoding="utf-8"))


def screen(name, step, index=0):
    found = [
        call
        for item in snapshot(name)["steps"]
        if item["step"] == step
        for call in item["calls"]
        if call["method"] in {"send", "edit", "photo"}
    ]
    return found[index]


def label(text):
    # The theme puts an emoji before the label; the catalog holds only the words.
    first, _, rest = text.partition(" ")
    return rest if rest and not first[0].isalnum() else text


def labels(call):
    return [[label(button["text"]) for button in row] for row in call["keyboard"]]


def stage0(text):
    """The catalog text in the wording of the stage 0 snapshots: the owner renamed «Подписки»
    and «Принять» for stage 3 (plan 10.14 item 6, row 3.2), and «Telegram Stars» and the
    checkout sentence follow spec 8.3 (row 3.4)."""
    text = re.sub(r"^Мои подписки \(\d+\)$", "Подписки", text)
    text = text.replace("Звёзды Telegram", "Telegram Stars")
    text = text.replace(
        "Оплачивая, вы принимаете пользовательское соглашение.",
        "Создавая заказ, вы подтверждаете согласие с текущим Пользовательским соглашением "
        "и Политикой конфиденциальности.",
    )
    return text.replace("Принимаю условия", "Принять")


# Row 3.6, owner 2.12.2026: the core bot has no autorenewal or promo channels, and a new code replaces the
# waiting one (spec 4.5); the stage 0 snapshots keep the old sentences.
AUTORENEWAL = (
    " При автопродлении скидка применяется только по подтверждённым условиям банковского согласия."
)


def stage0_faq_promos(text):
    """`faq_promos` in the stage 0 wording: with the promo channels and autorenewal sentences."""
    return (
        text.replace(
            "по своим условиям, итоговая скидка",
            "по своим условиям. Каналы с актуальными кодами перечислены ниже, если их указал "
            "владелец; итоговая скидка",
        )
        + AUTORENEWAL
    )


def stage0_promo(text):
    """`promo_pending` in the stage 0 wording."""
    return text.replace(
        "Новый код заменит текущий.", "Новый код можно активировать после использования текущего."
    )


NAV = [r("button_back"), r("button_main")]
MENU = [
    [r("button_catalog")],
    [stage0(r("button_subscriptions", n=2)), r("button_profile")],
    [r("button_bonuses"), r("button_promo")],
    [r("button_faq")],
]


def test_main_menu_snapshot():
    call = screen("main_menu", "send: /start")
    assert (
        call["text"] == f"<b>🌐 {r('menu_title', brand=BRAND)}</b>\n\n{r('welcome', brand=BRAND)}"
    )
    assert labels(call) == MENU
    trial = screen("main_menu_trial", "send: /start")
    assert labels(trial) == [
        [r("button_catalog")],
        [r("button_trial"), stage0(r("button_subscriptions", n=0))],
        [r("button_profile"), r("button_bonuses")],
        [r("button_promo"), r("button_faq")],
    ]
    assert screen("stale_menu", "callback: s:expired")["text"] == call["text"]


def test_start_legal_snapshot():
    call = screen("start_legal", "send: /start")
    assert call["text"] == (
        f"<b>⚖️ {r('legal_title', brand=BRAND)}</b>\n\n{stage0(r('legal_body', brand=BRAND))}"
    )
    assert labels(call) == [
        [r("button_policy")],
        [r("button_terms")],
        [stage0(r("button_accept_legal"))],
    ]


def test_catalog_snapshot():
    call = screen("catalog", "press: Каталог")
    assert call["text"] == f"<b>🛒 {r('catalog_title')}</b>"
    assert labels(call)[-1] == NAV
    closed = screen("catalog_closed", "press: Каталог")
    assert closed["text"] == f"<b>🛒 {r('catalog_title')}</b>\n\n{r('catalog_empty')}"
    periods = screen("catalog", "press: Стандартный")
    assert periods["text"] == (
        f"<b>{r('periods_title')}</b>\n\n{r('periods_notice')}\n\nСтандартный\n\nПриватный доступ"
    )
    assert labels(periods)[-1] == NAV


def quote(method):
    rows = (
        ("🎯", "quote_target", r("quote_new_subscription")),
        ("⌛️", "quote_period", "30 дней"),
        ("💷", "quote_price", "75,00 ₽"),
        ("📉", "quote_discount", "0,00 ₽"),
        ("🪙", "quote_bonus", "0,00 ₽"),
        ("👛", "quote_credit", "0,00 ₽"),
        ("💳", "quote_total", "75,00 ₽"),
        ("📲", "quote_devices", "4"),
        ("🕒", "quote_expiry", "01.01.2027 03:00 МСК"),
        ("⏱", "quote_validity", "07.10.2026 23:00 МСК"),
    )
    lines = "\n".join(f"{emoji} <b>{r(key)}: </b>{value}" for emoji, key, value in rows)
    return (
        f"<b>🧾 {r('quote_title')}</b>\n\n{lines}\n\n"
        f"{r('quote_payment_method', method=method, amount='0,00 ₽')}\n\n"
        f"{stage0(r('checkout_legal'))}\n\n{LINKS}"
    )


def test_checkout_snapshot():
    sources = screen("checkout", "press: 1 месяц")
    assert sources["text"] == (
        f"<b>💸 {r('payment_sources_title')}</b>\n\n"
        f"{r('payment_sources_bonus', amount='20,00 ₽')}\n\n{r('payment_sources_promo')}"
    )
    assert labels(sources) == [[r("button_without_bonus")], [r("button_bonus_max")], NAV]
    methods = screen("checkout", "press: Без бонусов")
    assert methods["text"] == (
        f"<b>🗃 {r('payment_method_title')}</b>\n\n{r('payment_method_body')}\n\n"
        f"xRocket: {r('payment_method_unavailable')}"
    )
    review = screen("checkout", "press: Банковская карта")
    assert review["text"] == quote("Банковская карта")
    assert labels(review) == [[r("button_create_order")], [r("button_change_method")], NAV]
    order = screen("checkout", "press: Создать заказ")
    summary = r("order_summary", order="o1", status="Ожидает оплаты", amount="75,00 ₽")
    assert order["text"] == (
        f"<b>📑 {r('order_title')}</b>\n\n{summary}\n\n{LINKS}\n\n"
        f"⏱ <b>{r('order_pay_until')}: </b>01.12.2026 13:00 МСК\n\n{r('order_after_payment')}"
    )
    assert labels(order)[:3] == [
        [r("button_pay")],
        [r("button_order_support")],
        [r("button_my_subscriptions")],
    ]
    paid = screen("checkout_paid", "repeat: Создать заказ")
    assert paid["text"] == f"<b>📑 {r('order_title')}</b>\n\n{r('order_paid_ready')}\n\n{LINKS}"


def test_checkout_stars_snapshot():
    review = screen("checkout_stars", "press: Telegram Stars")
    assert review["text"] == quote(stage0(r("pay_stars")))
    order = screen("checkout_stars", "press: Создать заказ")
    summary = r("order_summary", order="o1", status="Ожидает оплаты", amount="75,00 ₽")
    assert order["text"] == (
        f"<b>📑 {r('order_title')}</b>\n\n{summary}\n\n{LINKS}\n\n{r('stars_invoice', stars=50)}"
    )


def test_subscriptions_snapshot():
    listing = screen("subscriptions", "press: Подписки")
    assert listing["text"] == f"<b>🗃 {r('subscriptions_title')}</b>\n\n{r('subscriptions_choose')}"
    assert labels(listing) == [
        [r("subscription_button", name="Стандартный", days_left="осталось 45 дней")],
        [r("subscription_button", name="Универсальный", days_left="осталось 3 дня")],
        NAV,
    ]
    card = screen("subscriptions", "press: Стандартный")
    body = r(
        "subscription_card",
        product="Стандартный",
        expires_at="15.01.2027 15:00 МСК",
        devices=3,
        status="Действует",
    )
    traffic = r("subscription_traffic", traffic="5,0 ГиБ", limit="100,0 ГиБ")
    observed = r("panel_observed", observed_at="01.12.2026 11:30 МСК")
    assert card["text"] == f"<b>Стандартный</b>\n\n{body}\n{traffic}\n{observed}"
    assert labels(card) == [
        [r("button_subscription_support")],
        [r("button_connect")],
        [r("button_renew")],
        [r("button_devices")],
        [r("button_upgrade")],
        NAV,
    ]
    connect = screen("subscriptions", "press: Подключить подписку")
    assert connect["text"] == (
        f"<b>🌐 {r('connect_title')}</b>\n\n{r('connect_instructions')}\n\n{r('connect_copy')}"
        "\n\n<code>https://vpn.example.test/sub/synthetic-limited</code>"
    )
    assert labels(connect) == [[r("button_qr")], [r("button_open_subscription")], NAV]
    assert screen("subscriptions", "press: QR-код подключения")["caption"] == r("qr_caption")


def test_devices_snapshot():
    devices = screen("devices", "press: Устройства")
    assert devices["text"] == (
        f"<b>💻 {r('devices_title')}</b>\n\n{r('devices_limit', limit=3)}\nТелефон\nНоутбук\n\n"
        f"{r('devices_traffic', traffic='5,0 ГиБ')}\n"
        f"{r('panel_observed', observed_at='01.12.2026 11:30 МСК')}"
    )
    confirm = screen("devices", "press: Отключить: Телефон")
    assert confirm["text"] == (
        f"<b>🗃 {r('revoke_confirm_title')}</b>\n\n{r('revoke_confirm_body', n=1)}"
    )
    pending = screen("devices", "press: Подтвердить отключение")
    assert pending["text"] == f"<b>💻 {r('devices_title')}</b>\n\n{r('operation_pending')}"
    rotate = screen("devices", "press: Перевыпустить ссылку")
    # The owner renamed the title (plan 10.14 item 6); the snapshot keeps the old one.
    assert rotate["text"] == f"<b>🗃 Перевыпустить ссылку?</b>\n\n{r('rotate_confirm_body')}"
    blocked = screen("devices_unlink_blocked", "press: Подтвердить отключение")
    assert blocked["text"] == f"<b>⚠️ {r('error_title')}</b>\n\n{r('devices_unlink_blocked')}"


def test_old_setting_keys_point_to_catalog_keys():
    assert set(OLD_SETTING_KEYS.values()) <= set(TEXTS)
    assert OLD_SETTING_KEYS["support_text"] == "support_text"
    assert OLD_SETTING_KEYS["bot_welcome_message"] == "welcome"


def test_faq_topics_match_todays_help_center():
    from types import SimpleNamespace

    from vless_shopbot_infrastructure.service_content import help_center

    plain = {item["id"]: item for item in help_center(SimpleNamespace(), {})["faq"]}
    periods = [{"months": 3, "discount_percent": 10}, {"months": 6, "discount_percent": 15}]
    full = help_center(SimpleNamespace(), {}, {"referral_percent": 10}, periods)["faq"]
    configured = {item["id"]: item for item in full}
    none = Html(r("faq_period_discounts_none"))
    some = Html(r("faq_period_discounts", discounts="3 мес. — 10%; 6 мес. — 15%"))
    for faq, discounts, terms in (
        (plain, none, Html(r("faq_referral_terms_none"))),
        (configured, some, Html(r("faq_referral_terms", percent=10))),
    ):
        assert faq["purchase"]["body"] == r("faq_purchase")
        assert faq["recurring"]["body"] == r("faq_recurring", period_discounts=discounts)
        assert faq["one_click"]["body"] == r("faq_one_click")
        assert faq["promos"]["body"] == stage0_faq_promos(
            r("faq_promos", period_discounts=discounts)
        )
        assert faq["referrals"]["body"] == r("faq_referrals", referral_terms=terms)
        for topic, item in faq.items():
            assert item["title"] == r(f"faq_{topic}_title")
    topic = screen("help", "press: Промокоды и скидки")
    assert topic["text"] == (
        f"<b>🛟 {r('faq_promos_title')}</b>\n\n"
        f"{stage0_faq_promos(r('faq_promos', period_discounts=none))}"
    )


# The literals of the old bot's channel gate (shop_bot/port/membership.py, removed in row 3.8).
OLD_CHANNEL_TEXTS = {
    "channel_required": "Подпишитесь на канал, чтобы пользоваться ботом.",
    "channel_check_failed": (
        "Не удалось проверить подписку на канал. Попробуйте позже или обратитесь в поддержку."
    ),
    "channel_not_configured": "Не удалось проверить подписку на канал. Обратитесь в поддержку.",
    "channel_title": "Подписка на канал",
    "button_channel_joined": "Я подписался",
    "button_channel_open": "Перейти в канал",
}


def test_channel_and_ban_texts_match_today():
    for key, old in OLD_CHANNEL_TEXTS.items():
        assert r(key, **dict.fromkeys(TEXTS[key].placeholders, BRAND)) == old
    middleware = (
        Path(__file__).resolve().parents[2] / "src/shop_bot/bot/middlewares.py"
    ).read_text(encoding="utf-8")
    assert f'"{r("banned", brand=BRAND)}"' in middleware


def test_profile_bonuses_referral_promo_help_snapshots():
    profile = screen("profile", "press: Профиль")
    assert profile["text"] == (
        f"<b>🪪 {r('profile_title')}</b>\n\n"
        f"🆔 <b>{r('profile_account')}: </b>9223372036854775700\n"
        f"✉️ <b>{r('profile_email')}: </b>{r('profile_email_none')}\n"
        f"💎 <b>{r('profile_bonus')}: </b>20,00 ₽"
    )
    bonuses = screen("bonuses_referral", "press: Бонусы")
    assert bonuses["text"] == (
        f"<b>🎉 {r('bonuses_title')}</b>\n\n{r('bonuses_balance', amount='20,00 ₽')}\n\n"
        f"{r('bonuses_guide')}"
    )
    referral = screen("bonuses_referral", "press: Реферальная система")["text"]
    assert referral.startswith(f"<b>🤲 {r('referral_title')}</b>\n\n{r('referral_guide')}\n\n")
    for key in ("referral_reward", "referral_invited", "referral_rewarded"):
        assert f"<b>{r(key)}: </b>" in referral
    assert f"📨 {r('referral_link')}\n" in referral
    promo = screen("promo", "press: Промокод")
    assert promo["text"] == f"<b>🎟 {r('promo_title')}</b>\n\n{r('promo_guide')}"
    active = screen("promo", "send: WELCOME10")
    assert active["text"] == (
        f"<b>🎟 {r('promo_title')}</b>\n\n{stage0_promo(r('promo_pending'))}\n\n"
        f"🔖 <b>{r('promo_code')}: </b>WELCOME10\n\n🎁 <b>{r('promo_reward')}: </b>Скидка 10%"
    )
    faq = screen("help", "press: FAQ")
    assert faq["text"] == f"<b>🛟 {r('faq_title')}</b>\n\n{r('faq_intro', brand=BRAND)}"


def test_trial_snapshot_opens_the_subscription():
    trial = screen("trial", "press: Пробный период")
    body = r(
        "subscription_card",
        product="Стандартный",
        expires_at="04.12.2026 12:00 МСК",
        devices=1,
        status="Действует",
    )
    name = r("subscription_name", name=r("button_trial"))
    traffic = r("subscription_traffic", traffic="недоступен", limit="недоступен")
    assert trial["text"] == (
        f"<b>Стандартный</b>\n\n{body}\n{name}\n{traffic}\n{r('panel_observed_unknown')}"
    )
    assert labels(trial) == [
        [r("button_subscription_support")],
        [r("button_connect")],
        [r("button_renew")],
        [r("button_devices")],
        [r("button_upgrade")],
        NAV,
    ]


# Button labels that come from data, not from the catalog: tariffs, periods, payment
# methods.
DATA_LABELS = {
    "Стандартный",
    "Универсальный",
    "Банковская карта",
    "Криптовалюта (−5%)",
}
PERIOD = re.compile(r"\d+ месяц(а|ев)? \(\d+ дней\)( · скидка \d+%)? · [\d ]+,\d\d ₽")


def button_patterns():
    patterns = []
    for text in TEXTS.values():
        if not text.plain:
            continue
        parts = []
        for literal, field, _, _ in string.Formatter().parse(text.default):
            parts.append(re.escape(literal))
            if field is not None:
                parts.append(".+")
        patterns.append(re.compile("".join(parts)))
    return patterns


def test_every_snapshot_button_comes_from_the_catalog_or_data():
    patterns = button_patterns()
    unknown = set()
    for path in sorted(SNAPSHOTS.glob("*.json")):
        for step in json.loads(path.read_text(encoding="utf-8"))["steps"]:
            for call in step["calls"]:
                for row in call.get("keyboard") or []:
                    for button in row:
                        text = label(button["text"])
                        if text in DATA_LABELS or PERIOD.fullmatch(text):
                            continue
                        if text in STAGE0_LABELS:
                            continue  # renamed by the owner (plan 10.14 item 6)
                        if not any(pattern.fullmatch(text) for pattern in patterns):
                            unknown.add(text)
    assert unknown == set()
