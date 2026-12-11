from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from conftest import user_response

from shop_bot.core.time import utcnow
from shop_bot.integrations.remnawave import client as client_module
from shop_bot.integrations.remnawave.client import RemnawaveClient
from shop_bot.integrations.remnawave.exceptions import RemnawaveError
from shop_bot.integrations.remnawave.models import UserAccess


@pytest.fixture(autouse=True)
def backoff(monkeypatch):
    """Retry pauses of the client, recorded instead of slept."""
    pauses = []

    async def sleep(delay):
        pauses.append(delay)

    monkeypatch.setattr(client_module, "asyncio", SimpleNamespace(sleep=sleep))
    return pauses


@pytest.mark.parametrize(
    "operation,method,path",
    [
        ("create", "POST", "/api/users"),
        ("get", "GET", "/api/users/1"),
        ("update", "PATCH", "/api/users"),
        ("enable", "POST", "/api/users/1/actions/enable"),
        ("disable", "POST", "/api/users/1/actions/disable"),
        ("subscription", "GET", "/api/users/1"),
        ("extend", "PATCH", "/api/users"),
    ],
)
async def test_user_operations(operation, method, path):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"response": user_response()})

    access = UserAccess(expireAt=utcnow() + timedelta(days=30), activeInternalSquads=[])
    async with RemnawaveClient(
        "https://panel.example/api/", "test-token", transport=httpx.MockTransport(handle)
    ) as client:
        if operation == "create":
            result = await client.create_user("shop_test", 100, access)
        elif operation == "get":
            result = await client.get_user(1)
        elif operation == "update":
            result = await client.update_user(1, access)
        elif operation in ("enable", "disable"):
            result = await client.set_enabled(1, operation == "enable")
        elif operation == "subscription":
            result = await client.subscription_url(1)
        else:
            result = await client.extend_expiration(1, 30)
    assert result
    assert requests[-1].method == method
    assert requests[-1].url.path == path
    assert requests[-1].headers["Authorization"] == "Bearer test-token"
    if operation == "extend":
        import json

        target = json.loads(requests[-1].content)["expireAt"]
        from shop_bot.core.time import parse_date

        assert parse_date(target) > utcnow() + timedelta(days=59)


@pytest.mark.parametrize(
    "status,data",
    [
        (401, {}),
        (500, {}),
        (200, {}),
        (200, {"response": {}}),
        (200, {"response": user_response(subscriptionUrl="vless://secret")}),
    ],
)
async def test_errors(status, data):
    async with RemnawaveClient(
        "https://panel.example",
        "secret",
        transport=httpx.MockTransport(lambda r: httpx.Response(status, json=data)),
    ) as client:
        with pytest.raises(RemnawaveError):
            await client.get_user(1)


async def test_timeout_and_safe_retries(backoff):
    count = 0

    def handle(request):
        nonlocal count
        count += 1
        raise httpx.ReadTimeout("secret-token URL")

    async with RemnawaveClient(
        "https://panel.example", "secret", transport=httpx.MockTransport(handle)
    ) as client:
        with pytest.raises(RemnawaveError, match="GET failed"):
            await client.get_user(1)
        assert count == 3
        assert backoff == [0.1, 0.2]
        with pytest.raises(RemnawaveError):
            await client.create_user(
                "test", 1, UserAccess(expireAt=utcnow(), activeInternalSquads=[])
            )
        assert count == 4
        assert backoff == [0.1, 0.2], "writes are not retried"


async def test_missing_user_and_delete():
    async with RemnawaveClient(
        "https://panel.example",
        "secret",
        transport=httpx.MockTransport(lambda r: httpx.Response(404 if r.method == "GET" else 204)),
    ) as client:
        assert await client.find_user("missing") is None
        await client.delete_user(1)


@pytest.mark.parametrize(
    "base", ["", "https://user:password@panel.example", "https://panel.example/?token=secret"]
)
def test_bad_configuration(base):
    with pytest.raises(ValueError):
        RemnawaveClient(base, "secret")
