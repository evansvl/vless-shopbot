"""Bot documents: templates against the owner's samples, conditional sections, numbering,
hashes, HTML (spec 8.6, plan 1.6)."""

import hashlib
import importlib
import json
import re
from dataclasses import replace
from datetime import date
from decimal import Decimal
from importlib import resources
from pathlib import Path

import pytest
from jinja2 import DictLoader, Environment
from markupsafe import escape

from vless_shopbot_core.legal import (
    KINDS,
    TEMPLATE_DATES,
    Labels,
    LegalData,
    LegalDataError,
    LegalTemplateError,
    Page,
    Referral,
    WithdrawalLine,
    latest_version,
    parse_markup,
    periods_text,
    render,
    to_html,
    to_text,
    version_date,
    versions,
)

FIXTURES = Path(__file__).parent / "fixtures" / "legal"
# A released template is never edited (spec 8.6): a text change goes into a new file vN+1.
# Version 1 is not released yet (placeholder date), so these hashes may still be updated.
RELEASED = {
    ("terms", 1): "5b69720bdb2e80060d2c0676e3e4ca542e570117691f2201a9cbcf72c699d1f4",
    ("policy", 1): "6108ce218fb508d200069c72f3b5ed2981c9abf8f452b1283736489d165bcb71",
}
LABELS = Labels(
    instruction="Подключить подписку",
    buy="Каталог",
    balance="Бонусы",
    referral="Реферальная система",
    support="Поддержка",
    documents="Документы",
    subscriptions="Подписки",
)


def sample_data() -> LegalData:
    raw = json.loads((FIXTURES / "sample.json").read_text(encoding="utf-8"))
    raw.pop("meta"), raw.pop("addresses")  # preview page header, not template data
    return LegalData.from_mapping(raw)


def normalise(text: str) -> str:
    """The sample with em-dashes replaced by the text rules (spec 8.6, "Templates")."""
    text = text.replace(" (далее — «", " (далее «")
    text = re.sub(r"^(\d+\.\d+\.) Пользователь — ", r"\1 Пользователь: ", text, flags=re.M)
    text = text.replace(" — в объёме", ", в объёме").replace(" — для ", ", для ")
    text = text.replace(" — при наличии", "")
    text = re.sub(r"(I+) уровень — (\d+%)", r"\1 уровень: \2", text)
    text = re.sub(r" — от (\d+)", r": от \1", text)
    return text.replace("по СБП / на банковскую карту", "по СБП или на банковскую карту")


def example(**overrides) -> LegalData:
    """Test bot @example_vpn_bot: all data is fake (plan 10.7)."""
    values = dict(
        brand="Example VPN",
        bot_username="example_vpn_bot",
        clients=["Happ", "v2RayTun"],
        periods_days=[30, 90, 180, 360],
        payment_methods=["card", "sbp", "stars"],
        labels=LABELS,
    )
    values.update(overrides)
    return LegalData.build(**values)


HISTORY = replace(LABELS, balance="Баланс", history="История операций")
WITHDRAW = replace(LABELS, link_account="Привязать счёт")
COMBINATIONS = {
    "nothing": example(),
    "main_balance": example(balance_enabled=True, labels=HISTORY),
    "balance_leftovers": example(balance_leftovers=True, labels=HISTORY),
    "referral_1_level_bonuses": example(
        referral_enabled=True, referral_levels=[10], welcome_percent=5, bonus_cap=100
    ),
    "referral_0_percent_welcome_only": example(
        referral_enabled=True, referral_levels=[0], welcome_percent=5
    ),
    "referral_2_levels_withdrawal_bank": example(
        referral_enabled=True,
        referral_levels=[20, 5],
        bonus_cap=50,
        withdrawal_enabled=True,
        withdrawal_min_kop={"sbp": 100_000, "card": 150_050},
        labels=WITHDRAW,
    ),
    "referral_3_levels_withdrawal_crypto_balance": example(
        referral_enabled=True,
        referral_levels=[50, 10, 5],
        withdrawal_enabled=True,
        withdrawal_min_kop={"sbp": 100_000, "card": 100_000, "ton": 10_000},
        balance_enabled=True,
        labels=replace(HISTORY, link_account="Привязать счёт"),
    ),
    "withdrawal_leftovers": example(
        referral_enabled=True,
        referral_levels=[10],
        bonus_cap=30,
        withdrawal_leftovers=True,
        withdrawal_min_kop={"usdt_trc20": 10_000},
        labels=WITHDRAW,
    ),
    "referral_finished_with_leftovers": example(
        withdrawal_leftovers=True,
        withdrawal_min_kop={"sbp": 100_000},
        labels=WITHDRAW,
    ),
    "fractional_percents": example(
        referral_enabled=True,
        referral_levels=[Decimal("2.5"), Decimal("0.50")],
        welcome_percent=Decimal("7.5"),
        bonus_cap=Decimal("33.30"),
    ),
    "devices_promos_hosted_days": example(
        device_limit=True,
        promo_codes=True,
        hosted=True,
        show_expiry=False,
        periods_days=[7, 30, 90],
        payment_methods=["stars"],
    ),
}


def numbering(text: str) -> None:
    """Sections 1..n and points 1..m in every section, without gaps."""
    section, point = 0, 0
    for line in text.splitlines():
        if m := re.match(r"^(\d+)\.(\d+)\. ", line):
            assert int(m[1]) == section and int(m[2]) == point + 1, line
            point += 1
        elif m := re.match(r"^(\d+)\. ", line):
            assert int(m[1]) == section + 1 and (section == 0 or point > 0), line
            section, point = section + 1, 0
    assert section > 0 and point > 0


@pytest.mark.parametrize("kind", KINDS)
def test_templates_with_sample_data_give_the_sample_text(kind):
    want = normalise((FIXTURES / f"{kind}.md").read_text(encoding="utf-8"))
    assert to_text(render(kind, sample_data())).splitlines() == want.splitlines()


@pytest.mark.parametrize("name", COMBINATIONS)
@pytest.mark.parametrize("kind", KINDS)
def test_feature_combinations_render_clean_text_with_contiguous_numbering(kind, name):
    data = COMBINATIONS[name]
    doc = render(kind, data)
    text = to_text(doc)
    numbering(text)
    for bad in ("None", "  ", " ,", " .", "()", "«»", "—", "{", "}", "@", "\n- ", "\n## "):
        assert bad not in text, (bad, text)
    if kind == "terms":
        assert [s.anchor for s in doc.sections].count("refund") == 1


def test_conditional_sections_follow_features():
    terms = {name: to_text(render("terms", d)) for name, d in COMBINATIONS.items()}
    policy = {name: to_text(render("policy", d)) for name, d in COMBINATIONS.items()}
    assert "Реферальная программа" not in terms["nothing"]
    assert "Основной баланс" not in terms["nothing"]
    assert "Месяц подписки равен 30 дням." in terms["nothing"]
    assert "Основной баланс и оплата" in terms["main_balance"]
    assert "Пополнение Основного баланса больше недоступно." in terms["balance_leftovers"]
    assert "Пополнение Основного баланса" not in terms["main_balance"]
    assert "I уровень: 20%, II уровень: 5%" in terms["referral_2_levels_withdrawal_bank"]
    assert "по СБП: от 1000 ₽;" in terms["referral_2_levels_withdrawal_bank"]
    assert "на банковскую карту: от 1500,50 ₽." in terms["referral_2_levels_withdrawal_bank"]
    assert "Бонусами можно оплатить до 50%" not in terms["referral_2_levels_withdrawal_bank"]
    assert "в криптовалюте TON: от 100 ₽." in terms["referral_3_levels_withdrawal_crypto_balance"]
    assert "Новое реферальное вознаграждение" in terms["withdrawal_leftovers"]
    assert "до 30% стоимости" in terms["withdrawal_leftovers"]
    assert "начисляется вознаграждение" not in terms["referral_0_percent_welcome_only"]
    assert "бонусами" not in terms["referral_0_percent_welcome_only"]
    assert "скидку 5% на первую оплату" in terms["referral_0_percent_welcome_only"]
    assert "Бонусами можно оплатить подписку полностью." in terms["referral_1_level_bonuses"]
    assert "Промокоды" in terms["devices_promos_hosted_days"]
    assert "7 дней, 1 месяц или 3 месяца" in terms["devices_promos_hosted_days"]
    assert "в разделе «Подписки»" in terms["devices_promos_hosted_days"]
    assert "платформе, на которой работает бот" in policy["devices_promos_hosted_days"]
    assert "платформе" not in policy["nothing"]
    assert "лимита устройств" in policy["devices_promos_hosted_days"]
    assert "Реквизиты для вывода" in policy["withdrawal_leftovers"]
    assert "адрес кошелька USDT (TRC20)" in policy["withdrawal_leftovers"]


@pytest.mark.parametrize("kind", KINDS)
def test_hashes_are_stable_for_the_same_input(kind):
    data = COMBINATIONS["referral_3_levels_withdrawal_crypto_balance"]
    again = LegalData.from_mapping(json.loads(json.dumps(data.to_mapping())))
    first, second = render(kind, data), render(kind, again)
    assert again == data
    assert (first.data_hash, first.conditions_hash) == (second.data_hash, second.conditions_hash)
    assert re.fullmatch(r"[0-9a-f]{64}", first.data_hash)
    assert render("terms", data).data_hash != render("policy", data).data_hash


def hashes(kind, data):
    doc = render(kind, data)
    return doc.data_hash, doc.conditions_hash


@pytest.mark.parametrize(
    "change",
    [
        dict(brand="Other VPN"),
        dict(bot_username="other_vpn_bot"),
        dict(clients=["Hiddify"]),
        dict(periods_days=[7, 30]),
        dict(payment_methods=["stars", "crypto"]),
        dict(labels=replace(HISTORY, balance="Кошелёк", buy="Тарифы", documents="Правила")),
        dict(show_expiry=False),
    ],
)
@pytest.mark.parametrize("kind", KINDS)
def test_brand_and_display_data_change_the_text_but_not_the_conditions(kind, change):
    base = dict(referral_enabled=True, balance_enabled=True, labels=HISTORY)
    before, after = hashes(kind, example(**base)), hashes(kind, example(**base | change))
    assert before[1] == after[1]
    if kind == "terms" or set(change) & {"brand", "bot_username", "labels"}:
        assert before[0] != after[0]


@pytest.mark.parametrize(
    ("change", "kinds"),
    [
        (dict(refund_hours=48), ("terms",)),
        (dict(referral_levels=[15]), ("terms",)),
        (dict(referral_levels=[10, 5]), ("terms",)),
        (dict(welcome_percent=10), ("terms",)),
        (dict(withdrawal_enabled=False), ("terms", "policy")),
        (dict(withdrawal_min_kop={"sbp": 50_000}), ("terms",)),
        (dict(withdrawal_min_kop={"sbp": 100_000, "ton": 100}), ("terms", "policy")),
        (dict(promo_codes=False), ("terms", "policy")),
        (dict(device_limit=True), ("policy",)),
        (dict(hosted=True), ("policy",)),
        (dict(balance_enabled=True, labels=WITHDRAW), ("terms", "policy")),
    ],
)
def test_conditions_change_with_refund_referral_and_sections(change, kinds):
    base = dict(
        referral_enabled=True,
        referral_levels=[10],
        welcome_percent=5,
        bonus_cap=100,
        withdrawal_enabled=True,
        withdrawal_min_kop={"sbp": 100_000},
        promo_codes=True,
        labels=WITHDRAW,
    )
    for kind in KINDS:
        before, after = hashes(kind, example(**base)), hashes(kind, example(**base | change))
        assert (before[1] != after[1]) == (kind in kinds), kind
        assert (before[0] != after[0]) == (kind in kinds), kind


def test_bonus_share_changes_conditions_when_rewards_are_bonuses():
    base = dict(referral_enabled=True, referral_levels=[10], bonus_cap=100)
    for kind, changed in (("terms", True), ("policy", False)):
        before, after = (
            hashes(kind, example(**base)),
            hashes(kind, example(**base | {"bonus_cap": 50})),
        )
        assert (before[1] != after[1]) is changed, kind


def test_html_page_escapes_brand_and_has_themes_print_and_anchor():
    data = example(brand='Эхо <b>&"VPN"</b>')
    doc = render("terms", data)
    page = to_html(doc, Page(3, date(2026, 11, 30), "https://bot.example/legal/terms/v3"))
    assert "<b>" not in page
    assert "<title>Пользовательское соглашение · Эхо &lt;b&gt;&amp;&#34;VPN&#34;&lt;/b&gt;" in page
    assert "Эхо &lt;b&gt;&amp;&#34;VPN&#34;&lt;/b&gt; · редакция 3 от 30.11.2026 · шаблон 1" in page
    assert "сервиса Эхо &lt;b&gt;&amp;&#34;VPN&#34;&lt;/b&gt;, предоставляемого" in page
    assert '<section id="refund">' in page
    assert '<a href="https://t.me/example_vpn_bot">https://t.me/example_vpn_bot</a>' in page
    assert '<a href="https://bot.example/legal/terms/v3">' in page
    assert "prefers-color-scheme: dark" in page and "@media print" in page and "@page" in page
    assert "<script" not in page and "{{" not in page and "{%" not in page
    assert '<span class="num">1.1.</span>' in page
    for kind in KINDS:
        assert "—" not in to_html(render(kind, data), Page(1, date(2026, 11, 30), ""))


def test_templates_are_found_through_importlib_resources_and_released_files_are_frozen():
    root = resources.files("vless_shopbot_core.legal") / "templates"
    assert root.joinpath("layout.html").is_file()
    for kind in KINDS:
        assert versions(kind) == tuple(range(1, latest_version(kind) + 1))
        for version in versions(kind):
            body = root.joinpath(kind, f"v{version}.md.j2").read_bytes()
            if (kind, version) in RELEASED:
                assert hashlib.sha256(body).hexdigest() == RELEASED[kind, version], (kind, version)
    assert set(RELEASED) <= {(k, v) for k in KINDS for v in versions(k)}


def test_unknown_kind_and_version_are_errors():
    with pytest.raises(LegalTemplateError):
        render("refund", example())
    with pytest.raises(LegalTemplateError):
        render("terms", example(), version=99)


@pytest.mark.parametrize(
    "markup",
    [
        "- пункт без раздела",
        "## Раздел\n  * строка без пункта",
        "## Раздел\nпросто строка",
        "## Раздел",
        "## А @refund\n- a\n## Б @refund\n- b",
        "## Раздел\n- пункт\n  + абзац\n  * строка после абзаца",
    ],
)
def test_bad_markup_is_a_template_error(markup):
    with pytest.raises(LegalTemplateError):
        parse_markup(markup)


def test_markup_structure():
    sections = parse_markup(
        "## Возвраты @refund\n- Пункт:\n  * один;\n  * два.\n  + Абзац.\n- Ещё."
    )
    assert sections[0].title == "Возвраты" and sections[0].anchor == "refund"
    assert sections[0].points[0].items == ("один;", "два.")
    assert sections[0].points[0].after == ("Абзац.",)
    assert sections[0].points[1].text == "Ещё."


def test_periods_text():
    assert periods_text([360, 30, 90, 180]) == "1, 3, 6 или 12 месяцев"
    assert periods_text([30]) == "1 месяц"
    assert periods_text([60]) == "2 месяца"
    assert periods_text([7, 30, 90]) == "7 дней, 1 месяц или 3 месяца"
    assert periods_text([1, 2]) == "1 день или 2 дня"


def test_sample_data_round_trips_through_the_mapping():
    data = sample_data()
    assert LegalData.from_mapping(data.to_mapping()) == data
    assert data.referral == Referral(
        levels=(50, 10, 5),
        welcome_percent=0,
        bonus_cap=0,
        withdrawal=(
            WithdrawalLine("по СБП или на банковскую карту", 1000),
            WithdrawalLine("в криптовалюте USDT (сеть TRC20) или TON", 100),
        ),
        withdrawal_details=(
            "номер телефона и банк для СБП, номер карты, адрес кошелька USDT (TRC20)",
            "TON",
        ),
    )


@pytest.mark.parametrize("value", [10, Decimal("10"), Decimal("10.0"), "10.00"])
def test_percent_forms_give_the_same_text_and_hashes(value):
    data = example(
        referral_enabled=True, referral_levels=[value, 5], welcome_percent=value, bonus_cap=value
    )
    plain = example(
        referral_enabled=True, referral_levels=[10, 5], welcome_percent=10, bonus_cap=10
    )
    for kind in KINDS:
        assert to_text(render(kind, data)) == to_text(render(kind, plain))
        assert hashes(kind, data) == hashes(kind, plain)


def test_fractional_percents_use_a_decimal_comma():
    text = to_text(render("terms", COMBINATIONS["fractional_percents"]))
    assert "I уровень: 2,5%, II уровень: 0,5%." in text
    assert "скидку 7,5% на первую оплату" in text
    assert "до 33,3% стоимости подписки" in text


def test_finished_referral_program_keeps_only_the_withdrawal_of_leftovers():
    data = COMBINATIONS["referral_finished_with_leftovers"]
    assert not data.referral_enabled and data.referral.levels == (0,)
    text = to_text(render("terms", data))
    assert (
        "Реферальная программа завершена. Новые вознаграждения не начисляются. "
        "Накопленное вознаграждение можно вывести, как описано ниже."
    ) in text
    assert "Вывод доступен только со средств Реферального баланса" in text
    assert "может приглашать" not in text
    assert "начисляется вознаграждение" not in text and "бонусами" not in text
    with pytest.raises(LegalDataError):
        replace(data, referral=replace(data.referral, levels=(Decimal(10),)))


def test_trailing_zero_levels_are_dropped_and_a_zero_first_level_is_rejected():
    data = example(referral_enabled=True, referral_levels=[10, 0, 0])
    assert data.referral.levels == (Decimal(10),)
    text = to_text(render("terms", data))
    assert "в размере 10% от суммы их оплат" in text and "II уровень" not in text
    with pytest.raises(LegalDataError, match="первого уровня 0%"):
        example(referral_enabled=True, referral_levels=[0, 5])


def test_balance_leftovers_do_not_promise_top_ups():
    off = to_text(render("terms", COMBINATIONS["balance_leftovers"]))
    on = to_text(render("terms", COMBINATIONS["main_balance"]))
    assert "Запуская бота или оплачивая подписку" in off
    assert (
        "Основной баланс пополнялся Пользователем ранее, остаток виден в разделе «Баланс»." in off
    )
    assert "пополняется Пользователем" not in off
    assert "Запуская бота, пополняя баланс или оплачивая подписку" in on
    assert "пополнялся" not in on


def test_policy_mentions_bonuses_when_the_agreement_pays_rewards_in_bonuses():
    leftovers = to_text(render("policy", COMBINATIONS["withdrawal_leftovers"]))
    assert "история оплат, бонусы." in leftovers
    assert "начисления и выплаты по Реферальному балансу, начисления бонусов." in leftovers
    assert "Для учёта оплат, Реферального баланса и бонусов," in leftovers
    balance = example(referral_enabled=True, balance_enabled=True, labels=HISTORY)
    text = to_text(render("policy", balance))
    assert "списаний Основного баланса, бонусы." in text
    assert "Для учёта Основного баланса, бонусов, проведения оплат" in text
    sample = to_text(render("policy", COMBINATIONS["referral_2_levels_withdrawal_bank"]))
    assert "бонус" not in sample


@pytest.mark.parametrize("brand", ["VPN {#1}", "VPN {{ brand }} {% if %}", "VPN }} #} %}"])
def test_jinja_like_brand_is_printed_as_is(brand):
    data = example(brand=brand)
    for kind in KINDS:
        doc = render(kind, data)
        assert f"сервис{'а' if kind == 'terms' else ''} {brand}, предоставляем" in to_text(doc)
        assert str(escape(brand)) in to_html(doc, Page(1, date(2026, 11, 30), ""))


def test_stray_jinja_delimiter_in_template_source_is_an_error(monkeypatch):
    module = importlib.import_module("vless_shopbot_core.legal.render")
    env = Environment(loader=DictLoader({"terms/v1.md.j2": "## Раздел\n- пункт }}\n"}))
    monkeypatch.setattr(module, "_environment", lambda: env)
    module._check_source.cache_clear()
    try:
        with pytest.raises(LegalTemplateError, match="Остаток Jinja"):
            module.render_markup("terms", example(), 1)
    finally:
        module._check_source.cache_clear()


def test_every_template_version_has_a_release_date():
    for kind in KINDS:
        for version in versions(kind):
            assert isinstance(version_date(kind, version), date)
    assert set(TEMPLATE_DATES) == {(k, v) for k in KINDS for v in versions(k)}
    with pytest.raises(LegalTemplateError):
        version_date("terms", 99)


def test_balance_leftovers_mention_both_top_ups_and_separate_payments():
    terms = to_text(render("terms", COMBINATIONS["balance_leftovers"]))
    policy = to_text(render("policy", COMBINATIONS["balance_leftovers"]))
    assert "тем же способом, которым осуществлялось пополнение или оплата." in terms
    assert "данные банковских карт при пополнении баланса и оплате:" in policy
    assert "для проведения пополнений, оплат и возвратов;" in policy
    on_terms = to_text(render("terms", COMBINATIONS["main_balance"]))
    on_policy = to_text(render("policy", COMBINATIONS["main_balance"]))
    assert "которым осуществлялось пополнение." in on_terms
    assert "при пополнении баланса:" in on_policy
    assert "для проведения пополнений и возвратов;" in on_policy
