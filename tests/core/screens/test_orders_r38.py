"""Row 3.8: rules of the old bot's order tests on the core order message and screens (memory).

Each test names the old test it replaces in its docstring (tests/retired_tests.toml, gap 4a).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from vless_shopbot_core.models import LegalDocument, LegalSet, Payment
from vless_shopbot_core.render import order_message, shop_texts
from vless_shopbot_core.settings import ShopSettings
from vless_shopbot_core.texts import TEXTS

from .fixture import Fixture
from .runner import open_world
from .test_info_promo import ports, press, screen
from .test_payments import latest_payment, to_quote

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
SETTINGS = ShopSettings.model_validate({"brand": {"name": "Example VPN"}})
TEXTS_OF_SHOP = shop_texts(SETTINGS)
READY = TEXTS["order_paid_ready"].default
PREPARING = TEXTS["order_paid_pending"].default
LINK_LATER = TEXTS["order_link_pending"].default


def _doc(kind: str) -> LegalDocument:
    return LegalDocument(
        id=f"{kind}-1",
        kind=kind,  # type: ignore[arg-type]
        version=1,
        template_version=1,
        conditions_hash=kind,
        url=f"https://docs.example.test/{kind}",
        effective_at=NOW,
    )


LEGAL = LegalSet(terms=_doc("terms"), policy=_doc("policy"))


# A closed order promises nothing (test_automatic_order_updates)


@pytest.mark.money
@given(
    status=st.sampled_from(["cancelled", "failed", "refunded", "charged_back", "pending"]),
    method=st.sampled_from(["merchant", "stars"]),
    url=st.sampled_from([None, "https://pay.example.test/invoice/pay-1"]),
    overdue=st.integers(min_value=0, max_value=10**6),
)
def test_a_closed_or_expired_order_never_promises_a_link_or_offers_to_pay(
    status, method, url, overdue
):
    """test_terminal_or_review_order_never_announces_future_checkout_link[*-canceled],
    [*-expired]: a cancelled, failed or refunded order, or a pending one past its end, has no
    «Оплатить», no «пришлём» and no stars invoice, whatever link the port still keeps."""
    expires = NOW - timedelta(seconds=overdue)
    payment = Payment(
        id="pay-1",
        kind="purchase",
        method=method,
        status=status,
        payer_tg_user_id=101,
        created_at=NOW - timedelta(days=1),
        terms=LEGAL.terms,
        amount_kop=None if method == "stars" else 9_900,
        amount_stars=66 if method == "stars" else None,
        confirmation_url=url,
        expires_at=expires if status == "pending" else NOW + timedelta(hours=1),
    )
    message = order_message(TEXTS_OF_SHOP, SETTINGS.appearance.timezone, payment, LEGAL, now=NOW)
    assert LINK_LATER not in message.text and "пришлём" not in message.text, message.text
    assert "Счёт Telegram Stars отправлен" not in message.text, message.text
    assert not any(b.url for row in message.buttons for b in row), message.buttons
    assert not any("Оплатить" in b.text for row in message.buttons for b in row)
    assert "Проверить оплату" not in str(message.buttons)


# A paid order says whether the access is ready (test_panel_freshness_display)


class Settling:
    """The merchant gateway whose check answers the settlement as still pending."""

    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def request_check(self, s, payment_id):
        check = await self.inner.request_check(s, payment_id)
        if check.settlement is None:
            return check
        return replace(check, settlement=replace(check.settlement, state="pending"))


class SettlingHarness:
    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def backends(self, s):
        built = self.inner.backends(s)
        return replace(built, merchant=Settling(built.merchant))


async def test_a_paid_order_whose_link_is_still_prepared_is_not_ready(memory_screens):
    """test_active_subscription_does_not_prove_own_order_is_ready[pending]: while the link of
    the paid order's subscription is prepared the order says «подключаем», never «Доступ
    выдан»; once it is ready, it says so."""
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await to_quote(world)
        await press(world, "Создать заказ")
        payment = await latest_payment(world)
        await world.harness.provider_paid(world.scope, payment.id)
        await press(world, "Проверить оплату")
        assert READY in screen(world)[0]
        sid = (await latest_payment(world)).subscription_id
        assert sid is not None
        state = memory_screens.platform.state(world.scope)
        owner, sub = state.subscriptions[sid]
        state.subscriptions[sid] = (owner, replace(sub, link_pending=True))
        await press(world, "Проверить оплату", last_screen=False)
        text = screen(world)[0]
        assert PREPARING in text and READY not in text and "Доступ выдан" not in text, text
        state.subscriptions[sid] = (owner, replace(sub, link_pending=False))
        await press(world, "Проверить оплату", last_screen=False)
        assert READY in screen(world)[0]
    finally:
        await world.close()


async def test_a_paid_order_whose_settlement_is_pending_is_not_ready(memory_screens):
    """test_active_subscription_does_not_prove_own_order_is_ready[pending]: the port recorded
    the payment but has not applied it yet (`Settlement.state` pending): «подключаем», not
    «Доступ выдан», even though the subscription is there."""
    memory_screens.harness = SettlingHarness(memory_screens.harness)
    world = await open_world(memory_screens, Fixture(subscriptions=False))
    try:
        await to_quote(world)
        await press(world, "Создать заказ")
        payment = await latest_payment(world)
        await world.harness.provider_paid(world.scope, payment.id)
        await press(world, "Проверить оплату")
        text = screen(world)[0]
        assert PREPARING in text and "Доступ выдан" not in text, text
        subs = await ports(world).subscriptions.list(world.scope, world.seeded.customer_id)
        assert len(subs) == 1
    finally:
        await world.close()
