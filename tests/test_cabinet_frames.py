"""Mini App кабинета открывается во фрейме Telegram Web, остальные страницы фреймы запрещают."""

from types import SimpleNamespace

import pytest

from shop_bot.bot_controller import BotController
from shop_bot.services.settings import initialize_credentials
from shop_bot.web.app import create_webhook_app
from shop_bot.web.routes import cabinet

TELEGRAM_WEB = (
    "https://web.telegram.org",
    "https://webk.telegram.org",
    "https://webz.telegram.org",
)


@pytest.fixture
def app():
    initialize_credentials()
    app = create_webhook_app(BotController())
    app.config.update(TESTING=True)
    return app


def frame_ancestors(response):
    policy = response.headers.get("Content-Security-Policy", "")
    for directive in policy.split(";"):
        name, _, value = directive.strip().partition(" ")
        if name == "frame-ancestors":
            return value.split()
    return None


def test_cabinet_page_allows_telegram_web_frames(app):
    response = app.test_client().get("/cabinet")
    assert response.status_code == 200
    assert "X-Frame-Options" not in response.headers
    assert set(frame_ancestors(response)) == set(TELEGRAM_WEB)


@pytest.mark.parametrize(
    "path", ["/login", "/healthz", "/legal/offer", "/cabinet/", "/cabinet/api/session"]
)
def test_other_paths_still_deny_frames(app, path):
    response = app.test_client().get(path)
    assert response.headers["X-Frame-Options"] == "DENY"
    assert frame_ancestors(response) == ["'none'"]


class FakeAuth:
    def __init__(self, accounts):
        pass

    def miniapp(self, init_data, address, **kwargs):
        return "session-token", {"account": {"id": 1}, "csrf_token": "csrf"}


def fake_runtime(secure):
    return SimpleNamespace(
        settings=SimpleNamespace(cookie_secure=secure),
        accounts=SimpleNamespace(),
        commerce=object(),
        redis=object(),
    )


def session_cookies(response):
    return [
        h for h in response.headers.getlist("Set-Cookie") if h.startswith(cabinet.COOKIE_NAME + "=")
    ]


def session_cookie(response):
    issued = [h for h in session_cookies(response) if "Max-Age=0" not in h]
    assert len(issued) == 1
    return issued[0]


def test_miniapp_session_cookie_works_inside_a_third_party_frame(app, monkeypatch):
    monkeypatch.setattr(cabinet, "_runtime", lambda: fake_runtime(True))
    monkeypatch.setattr(cabinet, "TelegramAuth", FakeAuth)
    response = app.test_client().post("/cabinet/api/auth", json={"init_data": "query_id=1"})
    assert response.status_code == 200
    cookie = session_cookie(response)
    assert "SameSite=None" in cookie
    assert "Secure" in cookie
    assert "Partitioned" in cookie
    assert "HttpOnly" in cookie
    assert "Path=/cabinet" in cookie


def test_session_cookie_stays_lax_without_https(app, monkeypatch):
    monkeypatch.setattr(cabinet, "_runtime", lambda: fake_runtime(False))
    monkeypatch.setattr(cabinet, "TelegramAuth", FakeAuth)
    response = app.test_client().post("/cabinet/api/auth", json={"init_data": "query_id=1"})
    cookie = session_cookie(response)
    assert "SameSite=Lax" in cookie
    assert "Partitioned" not in cookie


def test_logout_deletes_the_partitioned_cookie_and_the_old_one(app, monkeypatch):
    runtime = fake_runtime(True)
    runtime.accounts = SimpleNamespace(
        session=lambda token: ({"id": 1}, SimpleNamespace(id="s1", csrf="csrf")),
        logout=lambda session_id: None,
    )
    monkeypatch.setattr(cabinet, "_runtime", lambda: runtime)
    client = app.test_client()
    client.set_cookie(cabinet.COOKIE_NAME, "session-token", path="/cabinet")
    response = client.post("/cabinet/api/logout", json={}, headers={"X-Cabinet-CSRF": "csrf"})
    assert response.status_code == 200
    cookies = [
        h for h in response.headers.getlist("Set-Cookie") if h.startswith(cabinet.COOKIE_NAME + "=")
    ]
    assert len(cookies) == 2
    assert all("Max-Age=0" in c and "Path=/cabinet" in c for c in cookies)
    assert sum("Partitioned" in c for c in cookies) == 1


def test_cabinet_api_writes_need_json_without_the_form_cookie(app, monkeypatch):
    monkeypatch.setattr(cabinet, "_runtime", lambda: fake_runtime(True))
    monkeypatch.setattr(cabinet, "TelegramAuth", FakeAuth)
    client = app.test_client()
    # A cross-site form post: no Flask session cookie, no JSON. It must not reach the handler.
    form = client.post("/cabinet/api/auth", data={"init_data": "query_id=1"})
    assert form.status_code == 415
    assert not form.headers.getlist("Set-Cookie")


def test_admin_forms_keep_the_form_token(app):
    client = app.test_client()
    response = client.post("/login", data={"username": "admin", "password": "test-password-123456"})
    assert response.headers.get("Location", "").endswith("/login")
    assert client.get("/dashboard").status_code == 302


def test_login_removes_the_old_unpartitioned_cookie(app, monkeypatch):
    monkeypatch.setattr(cabinet, "_runtime", lambda: fake_runtime(True))
    monkeypatch.setattr(cabinet, "TelegramAuth", FakeAuth)
    client = app.test_client()
    client.set_cookie(cabinet.COOKIE_NAME, "old-token", path="/cabinet")
    response = client.post("/cabinet/api/auth", json={"init_data": "query_id=1"})
    cookies = session_cookies(response)
    removed = [c for c in cookies if "Max-Age=0" in c]
    assert len(removed) == 1
    assert "Partitioned" not in removed[0]
    assert "Path=/cabinet" in removed[0]
    assert "Partitioned" in session_cookie(response)
