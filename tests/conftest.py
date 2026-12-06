import json
from datetime import timedelta

import httpx
import pytest
from aiogram.client.session.base import BaseSession
from bot_api_limits import check as check_bot_api_limits

# Markers and levels (fast, commit, full, money): see tests/levels.py.
from levels import (  # noqa: F401
    pytest_addoption,
    pytest_collection_modifyitems,
    pytest_configure,
    pytest_configure_node,
)
from postgres_fixtures import (  # noqa: F401
    migrated_postgres,
    migrated_template,
    pytest_sessionfinish,
)
from screen_report import (  # noqa: F401
    pytest_runtest_logreport,
    pytest_runtest_makereport,
    pytest_terminal_summary,
)

from shop_bot.core.config import get_settings
from shop_bot.core.time import utcnow
from shop_bot.db.catalog import save_plan
from shop_bot.db.migrations import initialize_db
from shop_bot.db.repositories import register_user_if_not_exists, set_terms_agreed
from shop_bot.db.settings import ENV_KEYS, update_setting
from shop_bot.integrations.remnawave.client import RemnawaveClient
from shop_bot.services.subscriptions import runtime

_session_call = BaseSession.__call__


async def _limited_call(self, bot, method, timeout=None):
    """Every fake Telegram session refuses what real Telegram refuses (`bot_api_limits`)."""
    check_bot_api_limits(method)
    return await _session_call(self, bot, method, timeout)


BaseSession.__call__ = _limited_call


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("CUSTOMER_RUNTIME", "false")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "shop.db"))
    monkeypatch.setenv("SESSION_SECRET", "test-session-secret-0000000000000000000000000000")
    monkeypatch.setenv("PANEL_PASSWORD", "test-password-123456")
    monkeypatch.setenv("COOKIE_SECURE", "false")
    for key in ENV_KEYS:
        monkeypatch.setenv(key.upper(), "")
    get_settings.cache_clear()
    initialize_db()
    yield tmp_path
    get_settings.cache_clear()


@pytest.fixture
def customer():
    register_user_if_not_exists(100, "test_user")
    set_terms_agreed(100)
    save_plan(
        dict(
            plan_name="1 месяц",
            months="1",
            price="100",
            internal_squads="11111111-1111-4111-8111-111111111111",
        )
    )
    return 100


def user_response(**changes):
    data = dict(
        id=1,
        username="shop_test",
        shortUuid="short-test",
        status="ACTIVE",
        expireAt=(utcnow() + timedelta(days=30)).isoformat(),
        subscriptionUrl="https://subscription.example/secret",
    )
    data.update(changes)
    return data


class RemoteServer:
    def __init__(self):
        self.users = {}
        self.calls = []
        self.fail_writes = False
        self.lose_response = False

    def handle(self, request):
        path = request.url.path
        data = json.loads(request.content) if request.content else {}
        self.calls.append((request.method, path, data))
        if request.method == "GET":
            if "/by-username/" in path:
                result = next(
                    (u for u in self.users.values() if u["username"] == path.split("/")[-1]), None
                )
            else:
                result = self.users.get(int(path.split("/")[-1]))
            return httpx.Response(200, json={"response": result}) if result else httpx.Response(404)
        if self.fail_writes:
            return httpx.Response(503, json={"message": "secret never logged"})
        if "/actions/" in path:
            user_id = int(path.split("/")[-3])
            self.users[user_id]["status"] = "DISABLED" if path.endswith("/disable") else "ACTIVE"
        elif request.method == "POST":
            user_id = len(self.users) + 1
            self.users[user_id] = user_response(
                id=user_id,
                **{
                    k: v
                    for k, v in data.items()
                    if k in ("username", "expireAt", "status", "telegramId")
                },
            )
        elif request.method == "PATCH":
            user_id = data["id"]
            self.users[user_id].update(data)
        if self.lose_response:
            self.lose_response = False
            raise httpx.ReadTimeout("lost acknowledgement")
        return httpx.Response(200, json={"response": self.users[user_id]})

    def client(self):
        return RemnawaveClient(
            "https://panel.example", "secret", transport=httpx.MockTransport(self.handle)
        )


@pytest.fixture
def remote(monkeypatch):
    server = RemoteServer()
    monkeypatch.setattr(runtime, "remote_client", server.client)
    update_setting("remnawave_base_url", "https://panel.example")
    update_setting("remnawave_api_token", "secret")
    return server


@pytest.fixture
def payment_credentials():
    update_setting("platega_secret", "test-secret")
    update_setting("platega_merchant_id", "11111111-1111-4111-8111-111111111111")
    update_setting("cryptobot_token", "test-secret")
    update_setting("heleket_api_key", "test-secret")
    update_setting("heleket_merchant_id", "11111111-1111-4111-8111-111111111111")


@pytest.fixture(params=["platega", "cryptobot", "heleket"])
def payment_provider(request, payment_credentials):
    """Providers that confirm payments by webhook; Heleket only for invoices made before 3.0.0."""
    return request.param


@pytest.fixture(params=["platega", "cryptobot"])
def checkout_provider(request, payment_credentials):
    """Webhook providers that open new invoices: Heleket keeps only its old callback routes."""
    return request.param
