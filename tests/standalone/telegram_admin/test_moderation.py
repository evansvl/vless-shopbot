"""Device moderation and the owner's notice buttons in the Telegram admin (row 3.7) [S].

A real runtime on Postgres. A press only opens a confirmation; «Сохранить» moderates once with
the key of the draft. The buttons of a device alert (`a:adm.*`) and the signed `hw1:` ones lead
to the same confirmation; the server names the user of an event, a forged `hw1:` reaches
nothing, and a non-admin reaches no admin call with any of them.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import select

from vless_shopbot_core.notice_callbacks import owner_notice_callback
from vless_shopbot_infrastructure.db import Account, Device, DeviceUnlink, Subscription

from .drafts import refused_after_losing, stale_for_second_admin
from .test_identity import OWNER, SECOND, STRANGER, Admin, message, press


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


async def unlink_event(admin):
    """A customer with one unlinked device: (account id, unlink event id)."""
    await admin.feed(message("/start", STRANGER))
    with admin.runtime.db.transaction() as session:
        account = session.scalar(select(Account).where(Account.telegram_id == STRANGER))
        subscription = Subscription(account_id=account.id, seq=1, devices_limit=1)
        session.add(subscription)
        session.flush()
        device = Device(subscription_id=subscription.id, name="Example phone", revoked=True)
        session.add(device)
        session.flush()
        event = DeviceUnlink(
            id=str(uuid4()),
            account_id=account.id,
            original_account_id=account.id,
            subscription_id=subscription.id,
            device_id=device.id,
            completed_at=datetime.now(UTC),
        )
        session.add(event)
        return str(account.id), event.id


async def open_card(admin, uid=OWNER):
    await admin.feed(message("/start", uid))
    await admin.feed(press(admin.button("Админ-панель"), uid))
    await admin.feed(press(admin.button("Пользователи"), uid))
    await admin.feed(message(str(STRANGER), uid))
    await admin.feed(press(admin.button(str(STRANGER)), uid))


def moderations(admin):
    return [c for c in admin.console.calls if c == "bot_user_moderate"]


async def test_warn_from_the_card_asks_first_and_saves_once(admin):
    target, _ = await unlink_event(admin)
    await open_card(admin)
    assert "Предупреждения: 0/2" in last(admin).text
    await admin.feed(press(admin.button("Предупредить"), OWNER))
    screen = last(admin)
    assert "Действие: Предупредить пользователя" in screen.text
    assert moderations(admin) == []  # nothing changes on the press
    token = admin.button("Сохранить")
    await admin.feed(press(token, OWNER))
    assert "Ограничение сохранено" in last(admin).text and "Предупреждения: 1/2" in last(admin).text
    await admin.feed(press(token, OWNER))
    assert "Предупреждения: 1/2" in last(admin).text  # the same key: one warning
    await admin.feed(press(admin.button("Карточка пользователя"), OWNER))
    assert "Предупреждения: 1/2 · всего: 1" in last(admin).text
    assert any("Снять предупреждение" in label for label in labels(admin))


async def test_the_alert_buttons_open_the_confirmation_of_the_event(admin):
    target, event = await unlink_event(admin)
    await admin.feed(message("/start", OWNER))
    await admin.feed(press(f"a:adm.unlink.block:{event}", OWNER))
    assert "Заблокировать отвязку устройств" in last(admin).text
    assert f"Аккаунт получателя: {target}" in last(admin).text
    assert admin.console.calls[-2:] == ["bot_owner_device_notice", "bot_user_detail"]
    reasons = []
    real = admin.console.real.bot_user_moderate

    def moderate(actor, target_id, action, reason, key, confirmed=False):
        reasons.append((target_id, action, reason))
        return real(actor, target_id, action, reason, key, confirmed=confirmed)

    admin.console.real.bot_user_moderate = moderate
    await admin.feed(press(admin.button("Сохранить"), OWNER))
    assert "Отвязка устройств: заблокирована" in last(admin).text
    assert reasons == [
        (
            target,
            "block",
            f"Подтверждение действия block в карточке пользователя {target} через Telegram; событие отвязки {event}",
        )
    ]
    await admin.feed(press(f"a:adm.user:{target}", OWNER))
    assert "Карточка пользователя" in last(admin).text and "Разблокировать отвязку" in " ".join(
        labels(admin)
    )


async def test_signed_hw1_buttons_lead_to_the_same_drafts_and_forged_ones_to_nothing(admin):
    target, event = await unlink_event(admin)
    secret = admin.runtime.settings.secret_key
    await admin.feed(message("/start", OWNER))
    await admin.feed(press(owner_notice_callback("w", event, secret), OWNER))
    assert "Предупредить пользователя" in last(admin).text
    await admin.feed(press(owner_notice_callback("p", event, secret), OWNER))
    assert (
        "Карточка пользователя" in last(admin).text
        and f"Внутренний ID: {target}" in last(admin).text
    )
    admin.console.calls.clear()
    forged = owner_notice_callback("b", event, "x" * 40)
    valid = owner_notice_callback("w", event, secret)
    # Flip the last signature character; a fixed "0" equals the real one in 1 run of 16.
    tampered = valid[:-1] + ("1" if valid[-1] == "0" else "0")
    for data in (forged, tampered):
        await admin.feed(press(data, OWNER))
    assert admin.console.calls == []


@pytest.mark.parametrize("uid", [STRANGER, SECOND])
async def test_non_admins_and_admins_without_owner_rights_moderate_nothing(admin, uid, monkeypatch):
    target, event = await unlink_event(admin)
    secret = admin.runtime.settings.secret_key
    if uid == SECOND:
        real = admin.console.real.capabilities

        def as_admin(actor):
            info = real(actor)
            caps = set(info["capabilities"]) - {"device_unlinks_manage"}
            return {"staff_role": "admin", "capabilities": sorted(caps)}

        monkeypatch.setattr(admin.console.real, "capabilities", as_admin)
    await admin.feed(message("/start", uid))
    admin.console.calls.clear()
    before = admin.rows()
    for data in (
        f"a:adm.unlink.warn:{event}",
        f"a:adm.unlink.block:{event}",
        f"a:adm.user:{target}",
        owner_notice_callback("w", event, secret),
        owner_notice_callback("b", event, secret),
    ):
        await admin.feed(press(data, uid))
    calls = set(admin.console.calls)
    assert not {"bot_owner_device_notice", "bot_user_moderate"} & calls
    # The card of `a:adm.user` is an admin's right (users_read); a customer reaches nothing.
    assert calls == ({"capabilities", "bot_user_detail"} if uid == SECOND else set())
    assert admin.rows() == before


async def test_an_unknown_event_is_refused_by_the_server(admin):
    await unlink_event(admin)
    await admin.feed(message("/start", OWNER))
    await admin.feed(press(f"a:adm.unlink.warn:{uuid4()}", OWNER))
    assert admin.console.calls[-1] == "bot_owner_device_notice"
    assert "bot_user_moderate" not in admin.console.calls
    assert not any("Сохранить" in label for label in labels(admin))
    assert "не найден" in last(admin).text.lower()


async def test_moderation_needs_the_capability_and_the_server_s_can_moderate(admin, monkeypatch):
    await unlink_event(admin)
    await open_card(admin)
    token = admin.button("Предупредить")
    real = admin.console.real.capabilities

    def without(actor):
        info = real(actor)
        return {
            **info,
            "capabilities": sorted(set(info["capabilities"]) - {"device_unlinks_manage"}),
        }

    monkeypatch.setattr(admin.console.real, "capabilities", without)
    await admin.feed(press(admin.button("Пользователи"), OWNER))
    await admin.feed(message(str(STRANGER), OWNER))
    await admin.feed(press(admin.button(str(STRANGER)), OWNER))
    assert "Карточка пользователя" in last(admin).text
    assert not any("Предупредить" in label or "отвязку" in label for label in labels(admin))
    monkeypatch.setattr(admin.console.real, "capabilities", real)
    detail = admin.console.real.bot_user_detail
    monkeypatch.setattr(
        admin.console.real,
        "bot_user_detail",
        lambda *a, **k: {**detail(*a, **k), "can_moderate": False},
    )
    await admin.feed(press(token, OWNER))
    assert "Действие недоступно" in last(admin).text
    assert "bot_user_moderate" not in admin.console.calls


async def test_losing_device_unlinks_manage_before_save_refuses_it(admin, monkeypatch):
    await unlink_event(admin)
    await open_card(admin)
    await admin.feed(press(admin.button("Предупредить"), OWNER))
    token = admin.button("Сохранить")
    await refused_after_losing(
        admin, monkeypatch, "device_unlinks_manage", token, "bot_user_moderate"
    )


async def test_a_second_admin_gets_the_stale_screen_for_the_owner_s_moderation(admin):
    await unlink_event(admin)
    await open_card(admin)
    await admin.feed(press(admin.button("Предупредить"), OWNER))
    await stale_for_second_admin(admin, admin.button("Сохранить"), "bot_user_moderate")
