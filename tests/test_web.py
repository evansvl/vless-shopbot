import re

import pytest

from shop_bot.bot_controller import BotController
from shop_bot.core.config import Settings
from shop_bot.db.settings import get_setting, update_setting
from shop_bot.services.settings import initialize_credentials
from shop_bot.web.app import create_webhook_app


@pytest.fixture
def app():
    initialize_credentials()
    app = create_webhook_app(BotController())
    app.config.update(TESTING=True)
    return app


def token(client, page="/login"):
    response = client.get(page)
    assert response.status_code == 200
    return re.search(r'name="csrf_token" value="([^"]+)"', response.text)[1]


def login(client):
    return client.post(
        "/login",
        data=dict(csrf_token=token(client), username="admin", password="test-password-123456"),
    )


def test_config_validation():
    with pytest.raises(ValueError, match="SESSION_SECRET"):
        Settings(session_secret="short").validate_startup()


def test_web_initializes_and_renders_every_page(app, customer):
    client = app.test_client()
    assert client.get("/healthz").json == {"status": "ok"}
    assert client.get("/dashboard").status_code == 302
    assert login(client).status_code == 302
    for path in ("/dashboard", "/users", "/settings"):
        response = client.get(path)
        assert response.status_code == 200
        assert "csrf_token" in response.text
    assert client.get("/static/css/style.css").status_code == 200


def test_csrf_and_password_hash(app):
    client = app.test_client()
    # A login form without a CSRF token goes back to the login page and never signs in.
    response = client.post("/login", data={"username": "admin", "password": "test-password-123456"})
    assert response.status_code == 302 and response.location.endswith("/login")
    assert "Сессия формы входа устарела" in client.get("/login").text
    assert client.get("/dashboard").status_code == 302
    login(client)
    assert client.post("/settings", data={"panel_login": "attacker"}).status_code == 400
    assert get_setting("panel_password") is None
    assert get_setting("panel_password_hash").startswith("scrypt:")


def test_settings_preserve_absent_values_and_secrets(app):
    update_setting("telegram_bot_token", "secret-existing-token")
    update_setting("trial_enabled", "true")
    client = app.test_client()
    login(client)
    response = client.get("/settings")
    assert "secret-existing-token" not in response.text
    assert "scrypt:" not in response.text
    client.post(
        "/settings",
        data={
            "csrf_token": token(client, "/settings"),
            "remnawave_base_url": "https://panel.example",
        },
    )
    assert get_setting("trial_enabled") == "true"
    assert get_setting("telegram_bot_token") == "secret-existing-token"


def test_login_rate_limit(app):
    client = app.test_client()
    csrf = token(client)
    for _ in range(5):
        client.post("/login", data=dict(csrf_token=csrf, username="admin", password="wrong"))
    assert (
        client.post(
            "/login", data=dict(csrf_token=csrf, username="admin", password="test-password-123456")
        ).status_code
        == 429
    )


def test_unsigned_webhooks_rejected(app):
    client = app.test_client()
    assert (
        client.post("/cryptobot-webhook", json={"update_type": "invoice_paid"}).status_code == 403
    )
    assert client.post("/heleket-webhook", json={"status": "paid"}).status_code == 403


def test_authenticated_plan_save(app):
    client = app.test_client()
    login(client)
    response = client.post(
        "/add-plan",
        data=dict(
            csrf_token=token(client, "/settings"),
            plan_name="Month",
            months=1,
            price=100,
            internal_squads="11111111-1111-4111-8111-111111111111",
        ),
    )
    assert response.status_code == 302
    from shop_bot.db.catalog import get_plans

    assert len(get_plans()) == 1


def test_corrupt_tariff_configuration_remains_repairable(app):
    client = app.test_client()
    from shop_bot.db.catalog import save_plan
    from shop_bot.db.session import connect

    save_plan(
        dict(
            plan_name="test",
            months="1",
            price="100",
            internal_squads="11111111-1111-4111-8111-111111111111",
        )
    )
    with connect() as conn:
        conn.execute("UPDATE plans SET internal_squads='broken'")
    login(client)
    assert client.get("/settings").status_code == 200


@pytest.mark.parametrize("path", ["/yookassa-webhook", "/ton-webhook", "/tonconnect-manifest.json"])
def test_removed_routes_are_not_registered(app, path):
    assert path not in {rule.rule for rule in app.url_map.iter_rules()}
    client = app.test_client()
    assert client.get(path).status_code == 404
    assert client.post(path, json={}).status_code == 404


def test_settings_page_only_contains_current_provider_fields(app):
    client = app.test_client()
    login(client)
    text = client.get("/settings").text.lower()
    assert "platega_secret" in text and "cryptobot_token" in text
    assert "telegram_stars_rub_per_star" in text
    # Heleket opens no new invoices, so the page has no fields for it.
    assert "heleket" not in text
    for obsolete in (
        "yookassa",
        "tonconnect",
        "ton_wallet",
        "tonapi",
        "receipt_email",
        "sbp_enabled",
    ):
        assert obsolete not in text
