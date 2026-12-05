"""Bot data for documents: building from settings, validation, button texts (spec 8.4, 8.6)."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from vless_shopbot_core.legal import (
    Labels,
    LegalData,
    LegalDataError,
    WithdrawalLine,
    button_label,
    render,
    to_text,
    withdrawal_details,
    withdrawal_lines,
)

FIXTURES = Path(__file__).parent / "fixtures" / "legal"


def sample_data() -> LegalData:
    raw = json.loads((FIXTURES / "sample.json").read_text(encoding="utf-8"))
    raw.pop("meta"), raw.pop("addresses")
    return LegalData.from_mapping(raw)


def test_build_from_bot_settings_gives_the_sample_documents():
    labels = Labels(
        instruction=button_label("📖 Инструкция"),
        buy=button_label(
            '<tg-emoji emoji-id="5368324170671202286">🛒</tg-emoji> Оформить подписку'
        ),
        balance=button_label("💰 <b>Баланс</b>"),
        referral=button_label("🤝 Реферальная система"),
        support=button_label("💬 Поддержка"),
        documents=button_label("📄 Документы"),
        subscriptions=button_label("🔑 Мои подписки"),
        history=button_label("🧾 История операций"),
        link_account=button_label("🔗 Привязать счёт"),
    )
    built = LegalData.build(
        brand="Sample VPN",
        bot_username="@sample_vpn_bot",
        clients=["Happ", "INCY"],
        periods_days=[360, 30, 180, 90, 30],
        payment_methods=["crypto", "sbp", "card"],
        labels=labels,
        promo_codes=True,
        device_limit=True,
        balance_enabled=True,
        referral_enabled=True,
        referral_levels=[50, 10, 5],
        withdrawal_enabled=True,
        withdrawal_min_kop={"sbp": 100_000, "card": 100_000, "usdt_trc20": 10_000, "ton": 10_000},
    )
    assert built.periods_days == (30, 90, 180, 360) and built.month_30_days
    # The sample has no «Месяц подписки равен 30 дням» point: the owner added it later.
    built = replace(built, month_30_days=False)
    for kind in ("terms", "policy"):
        assert to_text(render(kind, built)) == to_text(render(kind, sample_data()))


def test_build_counts_leftovers_as_enabled_for_documents():
    labels = Labels("a", "b", "c", "d", "e", "f", "g", link_account="h")
    data = LegalData.build(
        brand="Example VPN",
        bot_username="example_vpn_bot",
        clients=["Happ"],
        periods_days=[30],
        payment_methods=["stars"],
        labels=labels,
        balance_leftovers=True,
        referral_enabled=True,
        withdrawal_leftovers=True,
        withdrawal_min_kop={"ton": 5_000},
    )
    assert data.features.main_balance and not data.balance_enabled
    assert data.features.referral_withdrawal and not data.withdrawal_enabled
    assert data.features.crypto_withdrawal
    off = LegalData.build(
        brand="Example VPN",
        bot_username="example_vpn_bot",
        clients=["Happ"],
        periods_days=[30],
        payment_methods=["stars"],
        labels=labels,
        withdrawal_min_kop={"ton": 5_000},
    )
    assert not off.features.referral_withdrawal and off.referral.withdrawal == ()
    assert off.labels.link_account is None
    referral_off = LegalData.build(
        brand="Example VPN",
        bot_username="example_vpn_bot",
        clients=["Happ"],
        periods_days=[30],
        payment_methods=["stars"],
        labels=labels,
        withdrawal_enabled=True,
        withdrawal_leftovers=True,
        withdrawal_min_kop={"sbp": 100_000},
    )
    assert referral_off.features.referral and referral_off.features.referral_withdrawal
    assert not referral_off.withdrawal_enabled


def test_withdrawal_lines_join_pairs_with_the_same_minimum():
    assert withdrawal_lines({"card": 100_000, "sbp": 100_000, "ton": 10_000}) == (
        WithdrawalLine("по СБП или на банковскую карту", 1000),
        WithdrawalLine("в криптовалюте TON", 100),
    )
    assert withdrawal_lines({"sbp": 100_000, "card": 100_050}) == (
        WithdrawalLine("по СБП", 1000),
        WithdrawalLine("на банковскую карту", "1000,50"),
    )
    assert withdrawal_details(["ton"]) == ("адрес кошелька TON",)
    with pytest.raises(LegalDataError):
        withdrawal_lines({"sbp": 0})


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("💬 Поддержка", "Поддержка"),
        ("📄 Документы", "Документы"),
        ("❤️ Избранное", "Избранное"),
        ("👍🏽 Отзывы", "Отзывы"),
        ('<tg-emoji emoji-id="1">🔥</tg-emoji>  <i>Каталог</i> ', "Каталог"),
        ("Тарифы &amp; цены", "Тарифы & цены"),
        ("← Назад", "← Назад"),
    ],
)
def test_button_label_drops_emoji_and_markup(text, label):
    assert button_label(text) == label


@pytest.mark.parametrize(
    "change",
    [
        dict(brand=" "),
        dict(brand="Эхо\n## Раздел"),
        dict(clients=("Happ\n- пункт",)),
        dict(bot_url="https://example.com/bot"),
        dict(clients=()),
        dict(refund_hours=0),
        dict(periods_days=(0,)),
        # Top-ups are on while the main balance is off for documents.
        dict(features=replace(sample_data().features, main_balance=False)),
        dict(features=replace(sample_data().features, referral=False)),
    ],
)
def test_invalid_data_is_rejected(change):
    with pytest.raises(LegalDataError):
        replace(sample_data(), **change)


def test_withdrawal_needs_methods_details_and_link_account():
    data = sample_data()
    with pytest.raises(LegalDataError):
        replace(data, referral=replace(data.referral, withdrawal=()))
    with pytest.raises(LegalDataError):
        replace(data, labels=replace(data.labels, link_account=None))
    with pytest.raises(LegalDataError):
        replace(data, referral=replace(data.referral, levels=(1, 2, 3, 4)))
    with pytest.raises(LegalDataError):
        LegalData.from_mapping(data.to_mapping() | {"seller_name": "x"})


def test_unknown_payment_and_withdrawal_codes_are_rejected():
    labels = Labels("a", "b", "c", "d", "e", "f", "g")
    common = dict(
        brand="Example VPN",
        bot_username="example_vpn_bot",
        clients=["Happ"],
        periods_days=[30],
        labels=labels,
    )
    with pytest.raises(LegalDataError):
        LegalData.build(**common, payment_methods=["paypal"])
    with pytest.raises(LegalDataError):
        LegalData.build(**common, payment_methods=["stars"], withdrawal_min_kop={"paypal": 1})
