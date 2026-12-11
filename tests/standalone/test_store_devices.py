"""Removing devices in standalone goes through the engine's moderation, as the running bot did.

With the installation's panel provider (a production `Commerce`, as in test_store_new_link.py),
`PanelBackend.remove_devices` refreshes `v5_devices` from the panel and queues the engine's
`device_revoke` jobs with the unlink mode, so the worker records `v9_device_unlinks` and tells
the owner. The owner's ban refuses before anything is queued. All data is made up.
"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from shop_bot.standalone.store import COMMERCE_KEY
from vless_shopbot_core.errors import Forbidden
from vless_shopbot_core.testing.contracts._support import customer, key
from vless_shopbot_infrastructure.db import Account, Job, Setting

from .test_store_new_link import RotatingPanel, _now, production_commerce


class DevicesPanel(RotatingPanel):
    """The rotating fake Remnawave that also lists HWID devices of its users."""

    def __init__(self) -> None:
        super().__init__()
        self.hwids: dict[int, list[dict]] = {}

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/")
        if request.method == "GET" and path.startswith("hwid/devices/"):
            user_id = int(path.rsplit("/", 1)[-1])
            listed = self.hwids.get(user_id, [])
            self.calls.append((request.method, path, None))
            return httpx.Response(200, json={"response": {"devices": listed, "total": len(listed)}})
        return super().handle(request)

    def add(self, user_id: int, hwid: str, model: str) -> None:
        self.hwids.setdefault(user_id, []).append(
            {
                "hwid": hwid,
                "userId": user_id,
                "platform": "Android",
                "deviceModel": model,
                "createdAt": _now(),
                "updatedAt": _now(),
            }
        )


async def _shop_with_devices(h):
    """`_production_shop` of test_store_new_link.py with the panel that lists devices."""
    s = await h.new_shop()
    shop = h.shop(s)
    panel = DevicesPanel()
    commerce = production_commerce(shop, panel)
    shop.ctx.extra[COMMERCE_KEY] = commerce
    with shop.db.transaction() as session:
        marker = session.get(Setting, "application_instance")
        marker.value = {"id": s.shop_id, "source": "sqlite-reviewed-empty-commerce"}
        session.add(Setting(key="production_admission", value={"scope_id": s.shop_id}))
    return s, shop, panel, commerce


@pytest.fixture
async def provisioned(standalone_harness):
    h = standalone_harness
    s, shop, panel, commerce = await _shop_with_devices(h)
    b = h.backends(s)
    c = await customer(h, s)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))
    commerce.provisioning.run_jobs()
    (user,) = panel.users.values()
    panel.add(user["id"], "example-hwid-1", "Example Phone")
    panel.add(user["id"], "example-hwid-2", "Example Laptop")
    return h, s, shop, b, c, trial


def _revoke_jobs(shop):
    with shop.db.transaction() as session:
        return [
            (job.payload["hwid"], job.payload["unlink_mode"], job.state)
            for job in session.scalars(select(Job).where(Job.kind == "device_revoke"))
        ]


async def test_removal_queues_the_engines_moderated_revoke(provisioned):
    h, s, shop, b, c, trial = provisioned
    first = key(s)
    assert await b.panel.remove_devices(s, trial, ["example-hwid-1"], False, first) == "pending"
    assert _revoke_jobs(shop) == [("example-hwid-1", "single", "pending")]
    # A repeat of the same confirmation sends the same request: nothing new is queued.
    assert await b.panel.remove_devices(s, trial, ["example-hwid-1"], False, first) == "pending"
    assert len(_revoke_jobs(shop)) == 1


async def test_remove_all_is_one_bulk_operation(provisioned):
    h, s, shop, b, c, trial = provisioned
    hwids = ["example-hwid-1", "example-hwid-2"]
    assert await b.panel.remove_devices(s, trial, hwids, True, key(s)) == "pending"
    assert sorted(_revoke_jobs(shop)) == [
        ("example-hwid-1", "bulk", "pending"),
        ("example-hwid-2", "bulk", "pending"),
    ]


async def test_the_owners_ban_queues_nothing(provisioned):
    h, s, shop, b, c, trial = provisioned
    with shop.db.transaction() as session:
        session.get(Account, int(c.id)).unlink_blocked = True
    with pytest.raises(Forbidden) as caught:
        await b.panel.remove_devices(s, trial, ["example-hwid-1"], False, key(s))
    assert caught.value.code == "device_unlink_blocked"
    assert _revoke_jobs(shop) == []
