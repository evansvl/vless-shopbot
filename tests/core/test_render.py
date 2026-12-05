"""Messages the core renders outside an update: the order and its link (row 3.5, spec 4.5, 8.3)."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from vless_shopbot_core.conversations import parse_stable
from vless_shopbot_core.models import (
    LegalDocument,
    LegalSet,
    Payment,
    Subscription,
    WithdrawalRequest,
)
from vless_shopbot_core.render import (
    CHECK_PAYMENT,
    order_message,
    payment_link,
    purchase_success,
    shop_texts,
    withdrawal_notice,
)
from vless_shopbot_core.settings import ShopSettings
from vless_shopbot_core.texts import TEXTS

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
SETTINGS = ShopSettings.model_validate({"brand": {"name": "Example VPN"}})
TEXTS_OF_SHOP = shop_texts(SETTINGS)
ZONE = SETTINGS.appearance.timezone


def doc(kind: str, url: str) -> LegalDocument:
    return LegalDocument(
        id=f"{kind}-1",
        kind=kind,
        version=1,
        template_version=1,
        conditions_hash=kind,
        url=url,
        effective_at=NOW,
    )


LEGAL = LegalSet(
    terms=doc("terms", "https://docs.example/terms?a=1&b=2"),
    policy=doc("policy", "https://docs.example/policy"),
)
LINK = Payment(
    id="pay-1",
    kind="purchase",
    method="merchant",
    status="pending",
    payer_tg_user_id=101,
    created_at=NOW,
    terms=LEGAL.terms,
    amount_kop=9900,
    confirmation_url="https://pay.example/invoice/pay-1",
    expires_at=NOW + timedelta(hours=4),
)
STARS = replace(LINK, method="stars", amount_kop=None, amount_stars=66, confirmation_url=None)


def t(key: str, **params) -> str:
    return TEXTS_OF_SHOP(key, **params)


def rows(message) -> list[list[str]]:
    return [[button.text for button in row] for row in message.buttons]


def callbacks(message) -> list[str]:
    return [b.callback_data for row in message.buttons for b in row if b.callback_data]


def order(payment: Payment, legal=LEGAL, **kwargs):
    return order_message(TEXTS_OF_SHOP, ZONE, payment, legal, now=NOW, **kwargs)


def test_a_link_order_shows_the_link_its_end_and_the_check():
    message = order(LINK)
    summary = t("order_summary", order="pay-1", status="Ожидает оплаты", amount="99,00 ₽")
    links = (
        '<a href="https://docs.example/terms?a=1&amp;b=2">Пользовательское соглашение</a>\n\n'
        '<a href="https://docs.example/policy">Политика конфиденциальности</a>'
    )
    assert message.text == (
        f"<b>📑 {t('order_title')}</b>\n\n{summary}\n\n{links}\n\n"
        f"⏱ <b>{t('order_pay_until')}: </b>01.12.2026 16:00 МСК\n\n{t('order_after_payment')}"
    )
    assert rows(message) == [
        ["✔️ Оплатить"],
        ["🔄 Проверить оплату"],
        ["💬 Поддержка по заказу"],
        ["🗂 Мои подписки"],
    ]
    pay = message.buttons[0][0]
    assert pay.url == LINK.confirmation_url and pay.style == "success"
    check = parse_stable(message.buttons[1][0].callback_data)
    assert check.name == CHECK_PAYMENT and check.data["id"] == "pay-1"
    assert callbacks(message)[1:] == ["a:support", "a:subscriptions"]


def test_an_expired_or_failed_order_offers_no_link():
    expired = order(replace(LINK, expires_at=NOW))
    assert "Состояние: Срок истёк" in expired.text and "Оплатить" not in expired.text
    assert rows(expired) == [["💬 Поддержка по заказу"], ["🗂 Мои подписки"]]
    failed = order(replace(LINK, status="failed"))
    assert "Состояние: Не удалось выполнить" in failed.text
    assert rows(failed) == rows(expired)


@pytest.mark.parametrize(
    ("status", "label"),
    [
        ("cancelled", "Отменено"),
        ("refunded", "Оплата возвращена"),
        ("charged_back", "Оплата возвращена"),
    ],
)
def test_a_closed_order_names_its_state(status, label):
    assert f"Состояние: {label}" in order(replace(LINK, status=status)).text


def test_a_link_still_being_prepared_says_it_comes_later():
    message = order(replace(LINK, confirmation_url=None))
    assert message.text.endswith(t("order_link_pending"))
    assert rows(message) == [["💬 Поддержка по заказу"], ["🗂 Мои подписки"]]


def test_a_stars_order_says_the_invoice_was_sent():
    message = order(STARS)
    summary = t("order_summary", order="pay-1", status="Ожидает оплаты", amount="66 ⭐")
    assert message.text.startswith(f"<b>📑 {t('order_title')}</b>\n\n{summary}\n\n")
    assert message.text.endswith(t("stars_invoice", stars=66))


def test_a_paid_order_shows_the_access_instead_of_the_summary():
    paid = replace(LINK, status="succeeded")
    assert order(paid).text == (
        f"<b>📑 {t('order_title')}</b>\n\n{t('order_paid_ready')}\n\n"
        '<a href="https://docs.example/terms?a=1&amp;b=2">Пользовательское соглашение</a>\n\n'
        '<a href="https://docs.example/policy">Политика конфиденциальности</a>'
    )
    assert t("order_paid_pending") in order(paid, paid="order_paid_pending").text
    assert "<a href" not in order(paid, legal=None).text


def test_the_link_message_has_the_main_menu_and_only_stable_buttons():
    message = payment_link(SETTINGS, LINK, LEGAL, now=NOW)
    assert message.text == order(LINK).text
    assert rows(message)[-1] == ["🏠 Главное меню"]
    assert all(data.startswith("a:") for data in callbacks(message))


def test_purchase_success_names_the_subscription_its_end_and_the_link():
    sub = Subscription(
        id="s1",
        seq=2,
        status="active",
        is_trial=False,
        started_at=NOW,
        expires_at=NOW + timedelta(days=30),
    )
    message = purchase_success(SETTINGS, sub, "https://sub.example/s?x=1&y=2")
    assert message.text == TEXTS["subscription_ready"].default.format(
        n=2, expires_at="31.12.2026 12:00 МСК", link="https://sub.example/s?x=1&amp;y=2"
    )
    assert callbacks(message) == ["a:subscriptions"]


def test_document_labels_are_escaped_inside_the_links():
    """A shop may name the buttons with & or <: plain button texts, escaped in the HTML."""
    settings = ShopSettings.model_validate(
        {
            "brand": {"name": "Example VPN"},
            "texts": {"overrides": {"button_terms": "Условия & <правила>"}},
        }
    )
    message = order_message(shop_texts(settings), ZONE, LINK, LEGAL, now=NOW)
    assert '">Условия &amp; &lt;правила&gt;</a>' in message.text


# Withdrawal notices (row 3.11, spec 4.14)


def withdrawal(status: str, reason: str | None = None) -> WithdrawalRequest:
    return WithdrawalRequest(
        id="example-withdrawal",
        method="card",
        amount_kop=20_000,
        status=status,  # type: ignore[arg-type]
        details_hint="•••• 1111",
        created_at=NOW,
        reason=reason,
        decided_at=NOW,
    )


def test_a_paid_withdrawal_notice_names_the_amount_and_opens_the_section():
    notice = withdrawal_notice(SETTINGS, withdrawal("paid"))
    assert notice.text == "Заявка на вывод 200,00 ₽ выплачена."
    [[button]] = notice.buttons
    assert button.text == "👥 Реферальная система"
    action = parse_stable(button.callback_data or "")
    assert action is not None and action.name == "referral" and not action.data


def test_a_rejected_withdrawal_notice_gives_the_reason_once_escaped():
    notice = withdrawal_notice(SETTINGS, withdrawal("rejected", "Карта <чужая>. "))
    assert notice.text == (
        "Заявку на вывод 200,00 ₽ отклонили. Причина: Карта &lt;чужая&gt;. "
        "Деньги вернулись на реферальный баланс."
    )


def test_a_request_cancelled_by_closing_the_bot_has_its_own_notice():
    notice = withdrawal_notice(SETTINGS, withdrawal("cancelled"), closing=True)
    assert notice.text == "Бот закрывается. Заявка на вывод 200,00 ₽ отменена."
    assert notice.buttons == ()


@pytest.mark.parametrize("status", ["pending", "cancelled"])
def test_no_notice_for_a_pending_request_or_the_customers_own_cancel(status):
    with pytest.raises(ValueError):
        withdrawal_notice(SETTINGS, withdrawal(status))


def test_the_notice_follows_the_shops_overrides():
    settings = SETTINGS.model_copy(
        update={
            "texts": SETTINGS.texts.model_copy(
                update={"overrides": {"withdraw_paid": "Выплатили {amount}."}}
            )
        }
    )
    assert withdrawal_notice(settings, withdrawal("paid")).text == "Выплатили 200,00 ₽."
