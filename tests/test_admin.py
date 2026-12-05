"""Admin authorization, persistent tariff editing and cross-surface consistency."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_bot import setup_bot, update
from test_web import login, token

from shop_bot.bot.notifications import deliver_pending
from shop_bot.bot_controller import BotController
from shop_bot.core.exceptions import ServiceError
from shop_bot.db import catalog, notifications
from shop_bot.db.migrations import initialize_db
from shop_bot.db.repositories import register_user_if_not_exists
from shop_bot.db.session import connect
from shop_bot.db.settings import update_setting
from shop_bot.services import broadcasts, tariffs
from shop_bot.services.settings import initialize_credentials
from shop_bot.web.app import create_webhook_app

SQUAD = "11111111-1111-4111-8111-111111111111"
PLAN = dict(
    plan_name="Стандарт",
    months="1",
    price="199.99",
    traffic_limit_bytes="0",
    device_limit="2",
    internal_squads=SQUAD,
)


@pytest.fixture
def app():
    initialize_credentials()
    application = create_webhook_app(BotController())
    application.config.update(TESTING=True)
    return application


@pytest.fixture
def admin_user(customer):
    update_setting("admin_telegram_id", str(customer))
    return customer


def calls_text(session):
    return "\n".join(getattr(call, "text", "") or "" for call in session.calls)


def callback_for(session, prefix):
    for method in reversed(session.calls):
        markup = getattr(method, "reply_markup", None)
        if markup:
            for row in getattr(markup, "inline_keyboard", []):
                for button in row:
                    if button.callback_data and button.callback_data.startswith(prefix):
                        return button.callback_data
    raise AssertionError(f"Missing button {prefix}")


async def test_admin_menu_and_non_admin_cannot_create(customer):
    bot, dp, session = await setup_bot()
    try:
        for event in (
            update(text="/admin"),
            update(callback="admin:tariff:new"),
            update(callback="admin:tariff:off:1"),
        ):
            await dp.feed_update(bot, event)
        assert "Тариф ·" not in calls_text(session)
        assert catalog.get_plan_by_id(1)["enabled"]
        update_setting("admin_telegram_id", str(customer))
        await dp.feed_update(bot, update(text="/admin"))
        assert "Админ-панель" in calls_text(session)
        assert callback_for(session, "admin:tariffs:") == "admin:tariffs:1"
    finally:
        await bot.session.close()


async def test_tariff_wizard_survives_dispatcher_restart_and_saves_once(admin_user, monkeypatch):
    async def squads():
        return [{"uuid": SQUAD, "name": "Основной"}]

    monkeypatch.setattr(tariffs, "squads", squads)
    bot, dp, session = await setup_bot()
    await dp.feed_update(bot, update(callback="admin:tariff:new"))
    await dp.feed_update(bot, update(text="Новый <тариф>"))
    await dp.feed_update(bot, update(text="не число"))
    state = dp.fsm.get_context(bot=bot, chat_id=100, user_id=100)
    assert (await state.get_data())["tariff_step"] == 1
    await bot.session.close()
    bot, dp, session = await setup_bot()
    try:
        for value in ("2", "299.50", "10737418240", "3"):
            await dp.feed_update(bot, update(text=value))
        await dp.feed_update(bot, update(callback="admin:squad:0"))
        await dp.feed_update(bot, update(callback="admin:tariff:squads_done"))
        assert "Новый &lt;тариф&gt;" in calls_text(session)
        save = callback_for(session, "admin:tariff:save:")
        await dp.feed_update(bot, update(callback=save))
        await dp.feed_update(bot, update(callback=save))
        new = catalog.get_plan_by_id(2)
        assert new["price_minor"] == 29950 and new["months"] == 2
        assert new["device_limit"] == 3 and new["traffic_limit_bytes"] == 10737418240
        assert len(catalog.get_plans()) == 2
    finally:
        await bot.session.close()


async def test_edit_disable_and_back_cancel_do_not_grant_access(admin_user):
    bot, dp, session = await setup_bot()
    try:
        await dp.feed_update(bot, update(callback="admin:tariff:edit:1"))
        await dp.feed_update(bot, update(text="Изменённый тариф"))
        for _ in range(5):
            await dp.feed_update(bot, update(callback="admin:tariff:keep"))
        await dp.feed_update(bot, update(callback=callback_for(session, "admin:tariff:save:")))
        assert catalog.get_plan_by_id(1)["plan_name"] == "Изменённый тариф"
        await dp.feed_update(bot, update(callback="admin:tariff:disable:1"))
        assert catalog.get_plan_by_id(1)["enabled"]
        await dp.feed_update(bot, update(callback="admin:tariff:off:1"))
        assert not catalog.get_plan_by_id(1)["enabled"]
        await dp.feed_update(bot, update(callback="admin:tariff:new"))
        await dp.feed_update(bot, update(callback="admin:home"))
        state = dp.fsm.get_context(bot=bot, chat_id=100, user_id=100)
        assert await state.get_state() is None
        with connect() as conn:
            assert conn.execute("SELECT count(*) FROM subscriptions").fetchone()[0] == 0
    finally:
        await bot.session.close()


async def test_admin_read_screens_lookup_and_stale_save(admin_user):
    bot, dp, session = await setup_bot()
    try:
        for cb in (
            "admin:stats",
            "admin:referrals:1",
            "admin:broadcasts",
            "admin:settings",
            "admin:users",
        ):
            await dp.feed_update(bot, update(callback=cb))
        await dp.feed_update(bot, update(text="@test_user"))
        assert "Telegram: 100" in calls_text(session)
        assert "Произошла ошибка" not in calls_text(session)
    finally:
        await bot.session.close()


def test_tariff_concurrent_confirmation_and_crash_after_commit(customer):
    request_key = str(uuid4())
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda _: tariffs.save(PLAN, request_key=request_key), range(4)))
    assert len(set(ids)) == 1
    initialize_db()
    assert tariffs.save(PLAN, request_key=request_key) == ids[0]
    assert len(catalog.get_plans()) == 2


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("price", "NaN"),
        ("months", "0"),
        ("device_limit", "-1"),
        ("internal_squads", "bad"),
        ("plan_name", " "),
    ],
)
def test_tariff_validation_shared(key, value):
    with pytest.raises(ServiceError):
        tariffs.validate_field(key, value)
    with pytest.raises(ServiceError):
        tariffs.save(PLAN | {key: value}, request_key=str(uuid4()))


def test_web_admin_tariffs_and_search(app, customer, monkeypatch):
    async def squads():
        return [{"uuid": SQUAD, "name": "Основной <сквад>"}]

    monkeypatch.setattr(tariffs, "squads", squads)
    client = app.test_client()
    for path in ("/admin", "/tariffs", "/broadcasts"):
        assert client.get(path).status_code == 302
    login(client)
    for path in ("/admin", "/tariffs", "/broadcasts", "/users?q=@test_user"):
        assert client.get(path).status_code == 200
    assert "Основной &lt;сквад&gt;" in client.get("/tariffs").text
    data = PLAN | {
        "csrf_token": token(client, "/tariffs"),
        "request_key": str(uuid4()),
        "return_to": "tariffs_page",
        "internal_squads": "",
        "squad_ids": SQUAD,
    }
    for _ in range(2):
        response = client.post("/add-plan", data=data)
        assert response.status_code == 302 and response.location.endswith("/tariffs")
    assert len(catalog.get_plans()) == 2
    assert "test_user" not in client.get("/users?q=not_found").text
    assert client.post("/add-plan", data=PLAN).status_code == 400


def test_web_broadcast_preview_does_not_enqueue_and_confirmation_is_idempotent(app, customer):
    client = app.test_client()
    login(client)
    data = dict(
        campaign_id=str(uuid4()), text="Hello <world>", csrf_token=token(client, "/broadcasts")
    )
    preview = client.post("/broadcasts/preview", data=data)
    assert "Hello &lt;world&gt;" in preview.text
    assert not broadcasts.list_campaigns()
    for _ in range(2):
        assert client.post("/broadcasts/send", data=data).status_code == 302
    assert broadcasts.list_campaigns()[0]["recipients"] == 1
    assert len(notifications.pending()) == 1
    assert client.post("/broadcasts/send", data={"text": "bad"}).status_code == 400


def test_broadcast_concurrent_queue_skips_banned_and_prioritizes_payments(customer):
    register_user_if_not_exists(200, "banned")
    with connect() as conn:
        conn.execute("UPDATE users SET is_banned=1 WHERE telegram_id=200")
    campaign = str(uuid4())
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: broadcasts.queue(campaign, {"text": "Hi"}), range(3)))
    assert len(notifications.pending()) == 1
    notifications.enqueue("payment:important", 100, {"kind": "test"})
    assert notifications.pending()[0]["dedupe_key"] == "payment:important"


async def test_broadcast_crash_after_send_is_quarantined_and_never_resent(customer, monkeypatch):
    broadcasts.queue(str(uuid4()), {"text": "Hello"})

    class Bot:
        id = 123
        calls = 0

        async def send_message(self, *args, **kwargs):
            self.calls += 1
            return SimpleNamespace(message_id=55)

    bot = Bot()
    original = notifications.finish

    def crash(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(notifications, "finish", crash)
    with pytest.raises(asyncio.CancelledError):
        await deliver_pending(bot)
    monkeypatch.setattr(notifications, "finish", original)
    notifications.recover_interrupted()
    await deliver_pending(bot)
    assert bot.calls == 1
    assert broadcasts.list_campaigns()[0]["uncertain"] == 1


def remove_device_event_migration_for_upgrade_test():
    with connect() as conn:
        conn.execute("DELETE FROM schema_migrations WHERE version=6")
        conn.execute("DROP TABLE device_events")


def test_v4_to_v5_preserves_all_customer_data_and_is_repeatable(customer):
    remove_device_event_migration_for_upgrade_test()
    with connect() as conn:
        conn.execute("DROP TABLE admin_tariff_saves")
        conn.execute("DROP TABLE broadcasts")
        conn.execute("DELETE FROM schema_migrations WHERE version=5")
        before = tuple(conn.execute("SELECT * FROM users").fetchone())
    initialize_db()
    initialize_db()
    with connect() as conn:
        assert tuple(conn.execute("SELECT * FROM users").fetchone()) == before
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 6
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


async def test_old_confirmation_cannot_save_a_new_draft(admin_user):
    from shop_bot.bot.states import TariffEditor
    from shop_bot.bot.storage import transition

    bot, dp, session = await setup_bot()
    try:
        state = dp.fsm.get_context(bot=bot, chat_id=100, user_id=100)
        await transition(
            state,
            TariffEditor.confirm,
            {"tariff_draft": PLAN, "tariff_step": 6, "tariff_request_key": str(uuid4())},
        )
        await dp.feed_update(bot, update(callback="admin:tariff:save:" + str(uuid4())))
        assert len(catalog.get_plans()) == 1
        assert "Кнопка устарела" in calls_text(session)
    finally:
        await bot.session.close()


async def test_unavailable_squads_allow_manual_input(admin_user, monkeypatch):
    from shop_bot.integrations.remnawave.exceptions import RemnawaveError

    async def offline():
        raise RemnawaveError("GET", 503)

    monkeypatch.setattr(tariffs, "squads", offline)
    bot, dp, session = await setup_bot()
    try:
        await dp.feed_update(bot, update(callback="admin:tariff:new"))
        for value in PLAN.values():
            await dp.feed_update(bot, update(text=value))
        await dp.feed_update(bot, update(callback=callback_for(session, "admin:tariff:save:")))
        assert len(catalog.get_plans()) == 2
    finally:
        await bot.session.close()


async def test_telegram_broadcast_confirmation_only_queues_once(admin_user):
    from shop_bot.bot.states import Broadcast
    from shop_bot.bot.storage import transition

    bot, dp, session = await setup_bot()
    try:
        state = dp.fsm.get_context(bot=bot, chat_id=100, user_id=100)
        await transition(
            state,
            Broadcast.waiting_for_confirmation,
            {
                "message_to_send": update(text="Test campaign").message.model_dump_json(),
                "campaign_id": str(uuid4()),
            },
        )
        await dp.feed_update(bot, update(callback="confirm_broadcast"))
        await dp.feed_update(bot, update(callback="confirm_broadcast"))
        assert len(broadcasts.list_campaigns()) == 1
        assert len(notifications.pending()) == 1
        assert not any(c.__api_method__ == "copyMessage" for c in session.calls)
    finally:
        await bot.session.close()


async def test_broadcast_media_uses_same_claim_and_completion(customer):
    broadcasts.queue(
        str(uuid4()),
        {
            "source_chat_id": 100,
            "source_message_id": 42,
            "button_text": "Открыть",
            "button_url": "https://example.com",
        },
    )

    class Bot:
        id = 123
        calls = 0

        async def copy_message(self, **kwargs):
            self.calls += 1
            assert kwargs["message_id"] == 42
            assert kwargs["reply_markup"].inline_keyboard[0][0].text == "Открыть"
            return SimpleNamespace(message_id=56)

    bot = Bot()
    await deliver_pending(bot)
    await deliver_pending(bot)
    assert bot.calls == 1
    result = broadcasts.list_campaigns()[0]
    assert result["sent"] == 1 and result["pending"] == 0


def test_web_tariff_outage_does_not_break_existing_settings(app, customer, monkeypatch):
    async def offline():
        raise ServiceError("Unavailable")

    monkeypatch.setattr(tariffs, "squads", offline)
    client = app.test_client()
    login(client)
    response = client.get("/tariffs")
    assert response.status_code == 200
    assert 'name="internal_squads"' in response.text
    assert "указать UUID вручную" in response.text
    assert client.get("/settings").status_code == 200


def test_admin_migration_failure_rolls_back_new_tables(customer, monkeypatch):
    import sqlite3

    from shop_bot.db.admin_migration import upgrade

    remove_device_event_migration_for_upgrade_test()
    with connect() as conn:
        conn.execute("DROP TABLE admin_tariff_saves")
        conn.execute("DROP TABLE broadcasts")
        conn.execute("DELETE FROM schema_migrations WHERE version=5")

    def interrupted(conn):
        upgrade(conn)
        raise sqlite3.OperationalError("Simulated crash")

    monkeypatch.setattr("shop_bot.db.migrations.admin_upgrade", interrupted)
    with pytest.raises(sqlite3.OperationalError):
        initialize_db()
    with connect() as conn:
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 4
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='broadcasts'").fetchone()
        assert conn.execute("SELECT count(*) FROM users").fetchone()[0] == 1
    monkeypatch.setattr("shop_bot.db.migrations.admin_upgrade", upgrade)
    initialize_db()
