"""Device moderation in the Telegram admin: rules the old bot's tests held (row 3.8).

A real runtime on Postgres. From `test_admin_dispatcher.py` and `test_owner_ui_round4.py` of the
old bot: one unlink recorded twice is one owner notice; two warnings from the notice and the
card block unlinks and reset the current warnings, while the paid subscription stays as it
was; an admin (not the owner) with `device_unlinks_manage` removes a warning after a review,
and the admin menu has no backups.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.db import Account, Device, Job, StaffRole, Subscription
from vless_shopbot_infrastructure.moderation import DeviceModeration

from .test_identity import OWNER, SECOND, STRANGER, Admin, message, press

HWID = "EXAMPLE-HWID-0002"


@pytest.fixture
async def admin(running_installation, monkeypatch):
    world = Admin(running_installation, monkeypatch)
    try:
        yield world
    finally:
        await world.close()


def last(admin):
    return admin.screens()[-1]


def labels(admin):
    markup = last(admin).reply_markup
    return [b.text for row in markup.inline_keyboard for b in row] if markup else []


async def customer_with_device(admin):
    """STRANGER with a paid subscription and one device: (account id, subscription id, device id)."""
    await admin.feed(message("/start", STRANGER))
    with admin.runtime.db.transaction() as session:
        account = session.scalar(select(Account).where(Account.telegram_id == STRANGER))
        subscription = Subscription(
            account_id=account.id,
            seq=1,
            devices_limit=1,
            expires_at=datetime.now(UTC) + timedelta(days=30),
        )
        session.add(subscription)
        session.flush()
        device = Device(subscription_id=subscription.id, name="Пример ноутбука", panel_hwid=HWID)
        session.add(device)
        session.flush()
        return account.id, subscription.id, device.id


def account_state(admin, account_id):
    with admin.runtime.db.transaction() as session:
        account = session.get(Account, account_id)
        return account.unlink_blocked, account.unlink_warnings, account.unlink_warnings_total


async def open_card(admin, uid=OWNER):
    await admin.feed(message("/start", uid))
    await admin.feed(press(admin.button("Админ-панель"), uid))
    await admin.feed(press(admin.button("Пользователи"), uid))
    await admin.feed(message(str(STRANGER), uid))
    await admin.feed(press(admin.button(str(STRANGER)), uid))
    assert "Карточка пользователя" in last(admin).text


async def test_two_warnings_from_an_alert_block_unlinks_and_keep_the_paid_subscription(admin):
    """`test_v9_owner_alert_warning_flow_uses_durable_shared_state_and_preserves_paid_access`.

    The standalone `Commerce` is live, so `DeviceModeration.complete` emits the owner's notice
    through `NotificationService` (its buttons are the signed `hw1:` ones), not an
    `owner_device_unlink` job: one unlink recorded twice is one notice."""
    from vless_shopbot_core.notice_callbacks import owner_notice_callback
    from vless_shopbot_infrastructure.db import DeviceUnlink, Notification

    runtime = admin.runtime
    await admin.feed(message("/start", OWNER))  # the owner's account receives the notice
    with runtime.db.transaction() as session:
        owner = session.scalar(select(Account).where(Account.telegram_id == OWNER))
        session.add(StaffRole(account_id=owner.id, role="owner", granted_by=owner.id))
    account_id, subscription_id, device_id = await customer_with_device(admin)
    with runtime.db.transaction() as session:
        before = session.get(Subscription, subscription_id)
        paid = (before.expires_at, before.devices_limit, before.version)
    moderation = DeviceModeration(runtime.commerce)
    recorded = []
    for _ in range(2):
        with runtime.db.transaction() as session:
            recorded.append(moderation.complete(session, account_id, subscription_id, device_id))
    assert recorded == [True, False]
    with runtime.db.transaction() as session:
        [event] = session.scalars(select(DeviceUnlink.id)).all()
        notices = session.scalars(
            select(Notification).where(Notification.kind == "device_unlink")
        ).all()
        assert [n.event_key for n in notices] == ["owner-device-unlink:" + event]
        assert HWID not in notices[0].body
        assert not session.scalars(select(Job).where(Job.kind == "owner_device_unlink")).all()

    # The first warning from the notice's signed button, saved twice: one warning.
    secret = runtime.settings.secret_key
    await admin.feed(press(owner_notice_callback("w", event, secret), OWNER))
    assert f"Аккаунт получателя: {account_id}" in last(admin).text
    save = admin.button("Сохранить")
    await admin.feed(press(save, OWNER))
    assert "Отвязка устройств: разрешена" in last(admin).text
    await admin.feed(press(save, OWNER))
    assert account_state(admin, account_id) == (False, 1, 1)
    # The second from the card: unlinks are blocked and the current warnings start again.
    await admin.feed(press(admin.button("Карточка пользователя"), OWNER))
    await admin.feed(press(admin.button("Предупредить"), OWNER))
    save = admin.button("Сохранить")
    await admin.feed(press(save, OWNER))
    assert "Отвязка устройств: заблокирована" in last(admin).text
    assert "Предупреждения: 0/2 · всего: 2" in last(admin).text
    await admin.feed(press(save, OWNER))
    assert account_state(admin, account_id) == (True, 0, 2)

    with runtime.db.transaction() as session:
        after = session.get(Subscription, subscription_id)
        assert (after.expires_at, after.devices_limit, after.version) == paid
        with pytest.raises(DomainError) as refused:
            moderation.assert_unlink_allowed(session.get(Account, account_id))
    assert refused.value.code == "device_unlink_blocked"


async def test_an_admin_with_device_unlinks_manage_removes_a_warning_after_a_review(
    admin, monkeypatch
):
    """`test_verified_admin_can_remove_warning_without_owner_security_or_backups`."""
    account_id, _, _ = await customer_with_device(admin)
    with admin.runtime.db.transaction() as session:
        account = session.get(Account, account_id)
        account.unlink_warnings, account.unlink_warnings_total = 1, 3
    real = admin.console.real.capabilities

    def as_admin(actor):
        info = real(actor)
        assert info["staff_role"] == "admin" or actor != SECOND  # the server's role
        return {"staff_role": "admin", "capabilities": ["users_read", "device_unlinks_manage"]}

    monkeypatch.setattr(admin.console.real, "capabilities", as_admin)
    reasons = []
    moderate = admin.console.real.bot_user_moderate

    def recorded(actor, target_id, action, reason, key, confirmed=False):
        reasons.append((action, reason))
        return moderate(actor, target_id, action, reason, key, confirmed=confirmed)

    monkeypatch.setattr(admin.console.real, "bot_user_moderate", recorded)

    await open_card(admin, SECOND)
    assert "Предупреждения: 1/2 · всего: 3" in last(admin).text
    shown = labels(admin)
    for label in ("Предупредить", "Блокировать отвязку", "Снять предупреждение"):
        assert any(label in text for text in shown), label
    await admin.feed(press(admin.button("Снять предупреждение"), SECOND))
    screen = last(admin)
    assert "Проверьте изменение" in screen.text
    assert "Действие: Снять одно предупреждение" in screen.text
    assert f"Аккаунт получателя: {account_id}" in screen.text
    assert "причин" not in screen.text.lower()  # the reason is written, not asked
    assert reasons == [] and account_state(admin, account_id) == (False, 1, 3)
    await admin.feed(press(admin.button("Сохранить"), SECOND))
    assert "Предупреждения: 0/2 · всего: 3" in last(admin).text
    assert account_state(admin, account_id) == (False, 0, 3)
    [(action, reason)] = reasons
    assert action == "remove_warning" and str(account_id) in reason

    await admin.feed(press(admin.button("Главное меню"), SECOND))
    await admin.feed(press(admin.button("Админ-панель"), SECOND))
    assert not any("Резерв" in text for text in labels(admin))
