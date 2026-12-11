"""A gift onto a paid subscription and a message with custom emoji (row 3.8) [M].

A real runtime on Postgres. From `test_v11_bot_owner_gift_and_premium_message_require_review_
before_real_service_write` of the old bot: nothing is written before «Сохранить»; a gift of the
subscription's own tariff extends that paid subscription once, keeping its identity and device
limit, as an unpaid «owner_gift» segment; an admin's message keeps its custom emoji.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from vless_shopbot_infrastructure.db import Account, Notification, Product, Segment, Subscription

from .test_identity import OWNER, STRANGER, Admin, message, press

pytestmark = pytest.mark.money

PRODUCT = "example-gift-paid"


@pytest.fixture
async def admin(running_installation, monkeypatch):
    world = Admin(running_installation, monkeypatch)
    with world.runtime.db.transaction() as session:
        session.add(
            Product(
                id=PRODUCT,
                code=PRODUCT,
                name="Подарочный тариф",
                tier_level=0,
                price=150,
                currency="RUB",
                included_devices=1,
                internal_squad_uuid="00000000-0000-4000-8000-00000000c005",
            )
        )
    try:
        yield world
    finally:
        await world.close()


def last(admin):
    return admin.screens()[-1]


async def paid_customer(admin):
    """STRANGER with a paid subscription of PRODUCT for two devices: (account, subscription)."""
    await admin.feed(message("/start", STRANGER))
    with admin.runtime.db.transaction() as session:
        account = session.scalar(select(Account.id).where(Account.telegram_id == STRANGER))
        start = datetime.now(UTC) - timedelta(days=1)
        subscription = Subscription(
            account_id=account,
            seq=1,
            product_id=PRODUCT,
            devices_limit=2,
            expires_at=start + timedelta(days=31),
        )
        session.add(subscription)
        session.flush()
        session.add(
            Segment(
                subscription_id=subscription.id,
                product_id=PRODUCT,
                starts_at=start,
                ends_at=subscription.expires_at,
                devices=2,
                paid_value=Decimal("150.00"),
                price_basis={},
                kind="paid",
            )
        )
        return account, subscription.id


def snapshot(admin, subscription_id):
    with admin.runtime.db.transaction() as session:
        sub = session.get(Subscription, subscription_id)
        gifts = session.scalars(
            select(Segment).where(
                Segment.subscription_id == subscription_id, Segment.kind == "owner_gift"
            )
        ).all()
        count = len(
            session.scalars(
                select(Subscription.id).where(Subscription.account_id == sub.account_id)
            ).all()
        )
        return (
            (sub.id, sub.account_id, sub.devices_limit, sub.expires_at, sub.version, count),
            [(g.paid_value, g.ends_at - g.starts_at) for g in gifts],
        )


async def open_card(admin):
    await admin.feed(message("/start", OWNER))
    await admin.feed(press(admin.button("Админ-панель"), OWNER))
    await admin.feed(press(admin.button("Пользователи"), OWNER))
    await admin.feed(message(str(STRANGER), OWNER))
    await admin.feed(press(admin.button(str(STRANGER)), OWNER))


async def test_a_gift_of_the_same_tariff_extends_the_paid_subscription_once(admin):
    _, subscription_id = await paid_customer(admin)
    before, gifts = snapshot(admin, subscription_id)
    assert gifts == []
    await open_card(admin)
    await admin.feed(press(admin.button("Подарить доступ"), OWNER))
    await admin.feed(press(admin.button("Подарочный тариф"), OWNER))
    await admin.feed(message("7", OWNER))
    assert "Дней в подарок: 7" in last(admin).text
    assert snapshot(admin, subscription_id) == (before, [])  # nothing before «Сохранить»
    save = admin.button("Сохранить")
    await admin.feed(press(save, OWNER))
    await admin.feed(press(save, OWNER))
    assert "Подарок сохранён" in last(admin).text
    after, gifts = snapshot(admin, subscription_id)
    sub_id, account, devices, expires, version, count = before
    assert after == (sub_id, account, devices, expires + timedelta(days=7), version + 1, count)
    assert gifts == [(Decimal("0.00"), timedelta(days=7))]


async def test_an_admin_message_keeps_its_custom_emoji(admin):
    account, _ = await paid_customer(admin)
    await open_card(admin)
    await admin.feed(press(admin.button("Сообщение пользователю"), OWNER))
    sent = message("☀️ Поддержка", OWNER)
    sent["message"]["entities"] = [
        {"type": "custom_emoji", "offset": 0, "length": 2, "custom_emoji_id": "123456789012345678"}
    ]
    await admin.feed(sent)
    with admin.runtime.db.transaction() as session:
        assert not session.scalars(select(Notification).where(Notification.kind == "support")).all()
    await admin.feed(press(admin.button("Сохранить"), OWNER))
    assert "Сообщение сохранено" in last(admin).text
    with admin.runtime.db.transaction() as session:
        [notice] = session.scalars(
            select(Notification).where(
                Notification.kind == "support", Notification.account_id == account
            )
        ).all()
        paragraph = notice.nodes[0]
    assert paragraph["type"] == "paragraph"
    emoji = paragraph["children"][0]
    assert (emoji["type"], emoji["id"]) == ("emoji", "123456789012345678")
