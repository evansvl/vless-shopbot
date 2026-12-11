"""The store's grants and «Сбросить ссылку» end to end through the production worker.

A trial and free days (the engine's owner grant and gift claim) must create and extend the
panel user, and «Сбросить ссылку» must give a new link. The installation's Commerce is built as
production builds it (`ApplicationPolicy`,
`RemnawaveProduction` over `ctx.panel_transport`), and `RotatingPanel` is a fake Remnawave 3.4
that, unlike `RemoteServer`, issues a new `shortUuid`, `subscriptionUrl` and `subRevokedAt` on
`actions/revoke`. All data is made up.
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
from sqlalchemy import select

from shop_bot.port.commerce import Commerce
from shop_bot.port.settings import ApplicationPolicy
from shop_bot.standalone.store import COMMERCE_KEY
from vless_shopbot_core.models import Promo
from vless_shopbot_core.testing.contracts._support import customer, key
from vless_shopbot_infrastructure.db import Job, Setting
from vless_shopbot_infrastructure.db import Subscription as SubscriptionRow
from vless_shopbot_infrastructure.panel_v3 import RemnawaveProduction

from .hooks.store import SQUADS, owner_settings

PANEL = "https://panel.example"
SUBSCRIPTIONS = "sub.vpn.example"


class RotatingPanel:
    """Users of a fake Remnawave 3.4 with the calls provisioning and rotation make."""

    def __init__(self) -> None:
        self.users: dict[int, dict] = {}
        self.calls: list[tuple[str, str, object]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/")
        body = json.loads(request.content) if request.content else {}
        self.calls.append((request.method, path, body))
        if request.method == "GET":
            return self._get(path)
        if request.method == "POST" and path == "users":
            return self._create(body)
        if request.method == "PATCH" and path == "users":
            self.users[int(body["id"])].update({k: v for k, v in body.items() if k != "id"})
            return self._ok(self.users[int(body["id"])])
        if request.method == "POST" and path.endswith("/actions/revoke"):
            user = self.users[int(path.split("/")[1])]
            if not body.get("revokeOnlyPasswords"):
                user.update(self._link(), subRevokedAt=_now())
            return self._ok(user)
        return httpx.Response(404)

    def _get(self, path: str) -> httpx.Response:
        parts = path.split("/")
        if parts[:2] == ["hwid", "devices"]:
            return httpx.Response(200, json={"response": {"devices": [], "total": 0}})
        if parts[:2] == ["users", "by-username"]:
            found = next((u for u in self.users.values() if u["username"] == parts[2]), None)
        elif parts[:2] == ["users", "by-short-uuid"]:
            found = next((u for u in self.users.values() if u["shortUuid"] == parts[2]), None)
        elif parts[0] == "users":
            found = self.users.get(int(parts[1]))
        else:
            found = None
        return self._ok(found) if found else httpx.Response(404)

    def _create(self, body: dict) -> httpx.Response:
        user_id = len(self.users) + 1
        user = {
            "id": user_id,
            "username": body["username"],
            "status": body.get("status", "ACTIVE"),
            "expireAt": body["expireAt"],
            "trafficLimitBytes": body.get("trafficLimitBytes", 0),
            "trafficLimitStrategy": body.get("trafficLimitStrategy", "NO_RESET"),
            "telegramId": body.get("telegramId"),
            "email": body.get("email"),
            "description": body.get("description"),
            "tag": body.get("tag"),
            "hwidDeviceLimit": body.get("hwidDeviceLimit", 0),
            "externalSquadUuid": body.get("externalSquadUuid"),
            "trojanPassword": "example-password",
            "ssPassword": "example-password",
            "vlessUuid": "30000000-0000-4000-8000-000000000003",
            "lastTriggeredThreshold": 0,
            "subRevokedAt": None,
            "lastTrafficResetAt": None,
            "createdAt": _now(),
            "updatedAt": _now(),
            "activeInternalSquads": [
                {"uuid": squad, "name": "Example"} for squad in body.get("activeInternalSquads", [])
            ],
            "userTraffic": {
                "usedTrafficBytes": 0,
                "lifetimeUsedTrafficBytes": 0,
                "onlineAt": None,
                "firstConnectedAt": None,
                "lastConnectedNodeUuid": None,
            },
        } | self._link()
        if body.get("shortUuid"):
            user["shortUuid"] = body["shortUuid"]
            user["subscriptionUrl"] = f"https://{SUBSCRIPTIONS}/{body['shortUuid']}"
        self.users[user_id] = user
        return self._ok(user)

    @staticmethod
    def _link() -> dict:
        short = secrets.token_hex(12)
        return {"shortUuid": short, "subscriptionUrl": f"https://{SUBSCRIPTIONS}/{short}"}

    @staticmethod
    def _ok(user: dict) -> httpx.Response:
        return httpx.Response(200, json={"response": user})


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def production_commerce(shop, panel: RotatingPanel) -> Commerce:
    settings = SimpleNamespace(
        application_instance=shop.scope.shop_id,
        bot_token=f"{shop.scope.tg_bot_id}:example-token",
        panel_base_url=PANEL,
        payment_checkout_hosts={},
    )
    policy = ApplicationPolicy(
        settings, shop.db, squads=sorted(SQUADS.values()), subscription_hosts=[SUBSCRIPTIONS]
    )
    shop.ctx.panel_transport = httpx.MockTransport(panel.handle)
    remnawave = RemnawaveProduction(
        runtime_policy=policy, token="example-token", transport=shop.ctx.panel_transport
    )
    remnawave.squads = set(SQUADS.values())
    return Commerce(
        shop.db,
        panel_provider=remnawave,
        runtime_policy=policy,
        public_settings=owner_settings(shop),
    )


def _row(shop, sub_id):
    with shop.db.transaction() as session:
        sub = session.get(SubscriptionRow, sub_id)
        jobs = {
            j.kind: (j.state, j.last_error)
            for j in session.scalars(select(Job).order_by(Job.available_at))
        }
        session.expunge_all()
        return sub, jobs


async def _production_shop(h):
    s = await h.new_shop()
    shop = h.shop(s)
    panel = RotatingPanel()
    commerce = production_commerce(shop, panel)
    shop.ctx.extra[COMMERCE_KEY] = commerce
    with shop.db.transaction() as session:
        # As the importer marks a real installation; live promo checks require it.
        marker = session.get(Setting, "application_instance")
        marker.value = {"id": s.shop_id, "source": "sqlite-reviewed-empty-commerce"}
        # The deployment's admission of this scope: verified panel facts count only with it.
        session.add(Setting(key="production_admission", value={"scope_id": s.shop_id}))
    return s, shop, panel, commerce


async def test_a_trial_and_free_days_reach_the_panel(standalone_harness):
    h = standalone_harness
    s, shop, panel, commerce = await _production_shop(h)
    b = h.backends(s)
    c = await customer(h, s)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))
    commerce.provisioning.run_jobs()
    sub, jobs = _row(shop, trial.id)
    assert jobs["provision"][0] == "done", jobs
    (user,) = panel.users.values()
    assert sub.panel_user_id == user["id"] and sub.short_uuid == user["shortUuid"]
    assert _instant(user["expireAt"]) == trial.expires_at

    await h.add_promo(
        s, Promo(code="EXAMPLE7", reward_type="free_days", reward_days=7, tariff_id="base")
    )
    assert b.promos is not None
    extended = await b.promos.apply_days(s, c.id, "EXAMPLE7", trial.id, key(s))
    assert extended.expires_at == trial.expires_at + timedelta(days=7)
    commerce.provisioning.run_jobs()
    _, jobs = _row(shop, trial.id)
    assert all(state == "done" for state, _ in jobs.values() if state != "pending"), jobs
    assert _instant(panel.users[user["id"]]["expireAt"]) == extended.expires_at


async def test_a_new_link_is_issued_by_the_panel_and_stored(standalone_harness):
    h = standalone_harness
    s, shop, panel, commerce = await _production_shop(h)
    b = h.backends(s)
    c = await customer(h, s)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))
    commerce.provisioning.run_jobs()
    first, jobs = _row(shop, trial.id)
    assert first.short_uuid and first.connection_url, jobs
    before = await b.subscriptions.connection(s, c.id, trial.id)
    assert before.url == first.connection_url

    await b.subscriptions.request_new_link(s, c.id, trial.id, key(s))
    _, jobs = _row(shop, trial.id)
    assert jobs["credential_rotate"][0] == "pending", jobs
    commerce.provisioning.run_jobs()

    rotated, jobs = _row(shop, trial.id)
    assert jobs["credential_rotate"][0] == "done", jobs
    assert rotated.short_uuid != first.short_uuid
    assert rotated.connection_url != first.connection_url
    after = await b.subscriptions.connection(s, c.id, trial.id)
    assert after.url == rotated.connection_url
    assert any(path.endswith("/actions/revoke") for _, path, _ in panel.calls)


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
