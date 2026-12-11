"""Sunrise presentation and authenticated, crash-safe device-event regressions."""

import hashlib
import hmac
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from test_subscriptions import paid_order
from test_web import login, token

from shop_bot.bot import admin_keyboards, keyboards
from shop_bot.bot.appearance import ICONS, EmojiFallback
from shop_bot.bot.notifications import _render
from shop_bot.bot_controller import BotController
from shop_bot.db import notifications
from shop_bot.db.migrations import initialize_db
from shop_bot.db.session import connect
from shop_bot.db.settings import get_setting, update_setting
from shop_bot.services import device_notifications, subscriptions
from shop_bot.services.settings import initialize_credentials
from shop_bot.web.app import create_webhook_app

SECRET = "testwebhooksecret000000000000000000000000000000"


@pytest.fixture
def app():
    initialize_credentials()
    app = create_webhook_app(BotController())
    app.config.update(TESTING=True)
    return app


@pytest.fixture
async def linked(customer, remote):
    await subscriptions.fulfill(paid_order(customer))
    update_setting("remnawave_webhook_secret", SECRET)
    update_setting("admin_telegram_id", "900, 900")
    return customer


def event(**changes):
    data = dict(
        scope="user_hwid_devices",
        event="user_hwid_devices.deleted",
        timestamp="2026-10-21T10:00:00.000Z",
        data=dict(user=dict(id=1), hwidUserDevice=dict(userId=1, hwid="device-test")),
    )
    return data | changes


def signed(data, **kwargs):
    raw = json.dumps(data, ensure_ascii=False, **kwargs).encode()
    return raw, hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()


def device_rows():
    with connect() as conn:
        return [
            dict(r)
            for r in conn.execute("SELECT * FROM notifications WHERE dedupe_key LIKE 'device:%'")
        ]


def test_reference_button_icons_and_colors_preserve_callbacks():
    menu = admin_keyboards.home()
    buttons = {b.callback_data: b for row in menu.inline_keyboard for b in row}
    assert buttons["admin:stats"].icon_custom_emoji_id == ICONS["stats"]
    assert buttons["back_to_main_menu"].style == "danger"
    assert buttons["back_to_main_menu"].icon_custom_emoji_id == ICONS["home"]
    main = keyboards.create_main_menu_keyboard([], True, True)
    buttons = {b.callback_data: b for row in main.inline_keyboard for b in row}
    assert buttons["admin:home"].style == "primary"
    assert buttons["show_profile"].icon_custom_emoji_id == "5771887475421090729"
    assert not any(button.callback_data == "show_notifications" for button in buttons.values())
    encoded = main.model_dump(mode="json", exclude_none=True)
    assert "icon_custom_emoji_id" in json.dumps(encoded)


async def test_emoji_rejection_falls_back_once_and_keeps_colors():
    middleware = EmojiFallback()
    method = SendMessage(chat_id=1, text="menu", reply_markup=admin_keyboards.home())
    calls = []

    async def request(bot, method):
        calls.append(method)
        if len(calls) == 1:
            raise TelegramBadRequest(method=method, message="BUTTON_CUSTOM_EMOJI_INVALID")
        return True

    assert await middleware(request, None, method)
    assert len(calls) == 2
    assert not any(
        b.icon_custom_emoji_id for row in calls[1].reply_markup.inline_keyboard for b in row
    )
    assert calls[1].reply_markup.inline_keyboard[-1][0].style == "danger"
    await middleware(request, None, method)
    assert len(calls) == 3


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError(),
        TelegramBadRequest(method=SendMessage(chat_id=1, text="x"), message="chat not found"),
    ],
)
async def test_cosmetic_fallback_never_retries_ambiguous_or_unrelated_failure(failure):
    calls = []

    async def request(bot, method):
        calls.append(method)
        raise failure

    with pytest.raises(type(failure)):
        await EmojiFallback()(
            request, None, SendMessage(chat_id=1, text="menu", reply_markup=admin_keyboards.home())
        )
    assert len(calls) == 1


def test_concurrent_device_callbacks_and_restart_are_idempotent(linked):
    raw, signature = signed(event())
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: device_notifications.accept(raw, signature), range(4)))
    initialize_db()
    device_notifications.accept(raw, signature)
    # Equivalent representation still correlates to the same semantic event.
    raw, signature = signed(event(), indent=2)
    device_notifications.accept(raw, signature)
    assert len(device_rows()) == 1
    payload = json.loads(device_rows()[0]["payload"])
    assert payload["total_count"] == payload["month_count"] == 1
    assert device_rows()[0]["telegram_id"] == 900


def test_device_timestamp_month_counts_and_no_remote_mutation(linked, remote):
    before = len(remote.calls)
    for timestamp in ("2026-09-30T23:00:00Z", "2026-10-21T10:00:00Z"):
        device_notifications.accept(*signed(event(timestamp=timestamp)))
    payload = json.loads(device_rows()[-1]["payload"])
    assert payload["total_count"] == 2 and payload["month_count"] == 1
    assert len(remote.calls) == before


def test_webhook_auth_raw_body_identity_unknown_user_and_other_scope(app, linked):
    client = app.test_client()
    raw, signature = signed(event(), indent=2)
    assert client.post("/remnawave-webhook", data=raw).status_code == 403
    assert (
        client.post(
            "/remnawave-webhook", data=raw + b" ", headers={"X-Remnawave-Signature": signature}
        ).status_code
        == 403
    )
    assert not device_rows()
    assert (
        client.post(
            "/remnawave-webhook", data=raw, headers={"X-Remnawave-Signature": signature}
        ).status_code
        == 200
    )
    malformed = event(data=dict(user=dict(id=1), hwidUserDevice=dict(userId=2, hwid="bad")))
    for payload, expected in [
        (malformed, 400),
        (event(data=dict(user=dict(id=77), hwidUserDevice=dict(userId=77, hwid="unknown"))), 200),
        (dict(scope="service", event="service.panel_started"), 200),
    ]:
        body, sig = signed(payload)
        assert (
            client.post(
                "/remnawave-webhook", data=body, headers={"X-Remnawave-Signature": sig}
            ).status_code
            == expected
        )
    assert len(device_rows()) == 1


@pytest.mark.parametrize(
    "data",
    [
        event(timestamp="not-date"),
        event(timestamp="2026-10-21T10:00:00"),
        event(data=dict(user=dict(id=True), hwidUserDevice=dict(userId=1, hwid="x"))),
    ],
)
def test_invalid_signed_event_cannot_mutate_database(linked, data):
    with pytest.raises(ValueError):
        device_notifications.accept(*signed(data))
    assert not device_rows()


def test_event_and_notifications_roll_back_together(linked, monkeypatch):
    original = device_notifications.connect

    @contextmanager
    def fail(**kwargs):
        with original(**kwargs) as conn:

            class Proxy:
                def execute(self, *args):
                    return conn.execute(*args)

                def executemany(self, *args):
                    raise RuntimeError("Crash before enqueue")

            yield Proxy()

    monkeypatch.setattr(device_notifications, "connect", fail)
    with pytest.raises(RuntimeError):
        device_notifications.accept(*signed(event()))
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM device_events").fetchone()[0] == 0
    monkeypatch.setattr(device_notifications, "connect", original)
    device_notifications.accept(*signed(event()))
    assert len(device_rows()) == 1


@pytest.mark.slow
def test_process_death_before_device_commit_is_recoverable(linked):
    script = """
import os
from shop_bot.db.session import connect
with connect(immediate=True) as c:
 c.execute("INSERT INTO device_events VALUES ('interrupted',1,'user_hwid_devices.deleted','2026-10-21T10:00:00+00:00','test')")
 os._exit(73)
"""
    process = subprocess.run(
        [sys.executable, "-c", script], env=os.environ.copy(), capture_output=True
    )
    assert process.returncode == 73
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM device_events").fetchone()[0] == 0
    device_notifications.accept(*signed(event()))
    assert len(device_rows()) == 1


def test_reference_text_escapes_customer_and_hwid(linked):
    device_notifications.accept(
        *signed(
            event(data=dict(user=dict(id=1), hwidUserDevice=dict(userId=1, hwid="<b>device</b>")))
        )
    )
    text, markup = _render(device_rows()[0])
    assert "🗑 Удаление устройства (Remnawave)" in text
    assert "&lt;b&gt;device&lt;/b&gt;" in text
    assert "за месяц/всего" in text and "Remnawave не передаёт" in text
    assert markup.inline_keyboard[0][0].callback_data == "admin:person:100"
    purchase, _ = _render(
        dict(
            payload=json.dumps(
                dict(
                    kind="admin_purchase",
                    username="<bad>",
                    user_id=100,
                    plan_name="<plan>",
                    amount="199.99",
                    provider="cryptobot",
                    action="extend",
                )
            )
        )
    )
    assert "📊 <b>Новая покупка!</b>" in purchase
    assert "Продление: &lt;plan&gt;" in purchase and "💠 Метод: CryptoBot" in purchase


def test_notification_history_routes_are_removed_and_settings_keep_secrets_masked(app, linked):
    device_notifications.accept(*signed(event()))
    client = app.test_client()
    assert client.get("/notifications").status_code == 404
    assert client.post("/notifications/1/read", data={}).status_code == 404
    login(client)
    assert SECRET not in client.get("/settings").text
    client.post(
        "/settings", data=dict(csrf_token=token(client, "/settings"), remnawave_webhook_secret="")
    )
    assert get_setting("remnawave_webhook_secret") == SECRET


def test_optional_webhook_secret_startup_validation():
    from shop_bot.core.config import Settings

    with pytest.raises(ValueError, match="REMNAWAVE_WEBHOOK_SECRET"):
        Settings(remnawave_webhook_secret="invalid", session_secret="x" * 40).validate_startup()
    Settings(remnawave_webhook_secret="", session_secret="x" * 40).validate_startup()


def test_v5_migration_preserves_uncertain_delivery_and_rolls_back_interruption(
    customer, monkeypatch
):
    from test_admin import remove_device_event_migration_for_upgrade_test

    from shop_bot.db.device_event_migration import upgrade

    notifications.enqueue("old", 100, {"kind": "admin_purchase"})
    with connect() as conn:
        conn.execute("UPDATE notifications SET status='uncertain',bot_id=44,error='OldAmbiguity'")
    remove_device_event_migration_for_upgrade_test()

    def interrupted(conn):
        upgrade(conn)
        raise RuntimeError("Interrupted schema upgrade")

    monkeypatch.setattr("shop_bot.db.migrations.device_event_upgrade", interrupted)
    with pytest.raises(RuntimeError):
        initialize_db()
    with connect() as conn:
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 5
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='device_events'").fetchone()
    monkeypatch.setattr("shop_bot.db.migrations.device_event_upgrade", upgrade)
    initialize_db()
    initialize_db()
    with connect() as conn:
        row = conn.execute(
            "SELECT status,bot_id,error FROM notifications WHERE dedupe_key='old'"
        ).fetchone()
    assert row["status"] == "uncertain" and row["bot_id"] == 44
    assert row["error"] == "OldAmbiguity"
