"""Row 3.8, review of 578503e item 2: a payment on review is restrictive in every status.

A payment the backend sent to review offers nothing to pay: no «Оплатить», no «Проверить
оплату», no stars invoice line, and the delayed link message of hosted (`render.payment_link`)
says «нужна проверка» instead of «Доступ выдан».
"""

from dataclasses import replace

import pytest

from vless_shopbot_core.render import payment_link

from .test_render import LEGAL, LINK, NOW, SETTINGS, STARS, callbacks, order, rows, t

PAY = ("Оплатить", "Проверить оплату")


@pytest.mark.parametrize("payment", [LINK, STARS], ids=["link", "stars"])
@pytest.mark.parametrize("status", ["pending", "failed", "canceled"])
def test_a_payment_on_review_offers_nothing_to_pay(payment, status):
    message = order(replace(payment, status=status, review=True))
    labels = [label for row in rows(message) for label in row]
    assert not any(pay in label for label in labels for pay in PAY), labels
    assert not any(data.startswith("a:check_payment") for data in callbacks(message))
    assert t("order_payment_review") in message.text, message.text
    assert t("stars_invoice", stars=66) not in message.text
    assert t("order_after_payment") not in message.text


@pytest.mark.parametrize("payment", [LINK, STARS], ids=["link", "stars"])
def test_a_paid_payment_on_review_says_so_whatever_the_caller_passes(payment):
    paid = replace(payment, status="succeeded", review=True)
    for kwargs in ({}, {"paid": "order_paid_ready"}, {"paid_text": "Баланс пополнен"}):
        text = order(paid, **kwargs).text
        assert t("order_paid_review") in text and t("order_paid_ready") not in text, kwargs


def test_the_delayed_link_message_of_a_paid_order_on_review_is_not_access_granted():
    message = payment_link(SETTINGS, replace(LINK, status="succeeded", review=True), LEGAL, now=NOW)
    assert t("order_paid_review") in message.text
    assert t("order_paid_ready") not in message.text


def test_a_payment_without_review_still_offers_its_link():
    labels = [label for row in rows(order(LINK)) for label in row]
    assert any("Оплатить" in label for label in labels), labels
