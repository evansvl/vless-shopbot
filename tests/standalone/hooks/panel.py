"""Harness hooks of the panel backend (row 2.4).

`seed` replaces `shop.remnawave` with `DevicePanel`, the fake Remnawave of `tests/conftest.py`
plus the HWID device endpoints, and points `ctx.panel_transport` at it. The panel address and
token are stored in the old setting keys, where the installation keeps them.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx
from sqlalchemy import select

from shop_bot.port.configuration import Configuration
from shop_bot.standalone.panel import LIVE_STATES, SYNC_KINDS
from vless_shopbot_infrastructure.db import Job, Subscription

from ..fakes import RemoteServer

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "panel", "2.4"
PANEL_URL = "https://panel.example"
PANEL_TOKEN = "example-panel-token"
DEVICES_PATH = "/api/hwid/devices/"


class DevicePanel(RemoteServer):
    """Fake Remnawave with `GET hwid/devices/{userId}` and `POST hwid/devices/delete`."""

    def __init__(self) -> None:
        super().__init__()
        self.devices: dict[int, list[dict]] = {}
        self.fail_devices = False
        self.odd_devices = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if not path.startswith(DEVICES_PATH):
            return super().handle(request)
        data = json.loads(request.content) if request.content else {}
        self.calls.append((request.method, path, data))
        if self.fail_devices:
            return httpx.Response(503, json={"message": "example outage"})
        if self.odd_devices:
            return httpx.Response(200, json={"response": {"devices": "example-not-a-list"}})
        if request.method == "GET":
            user_id = int(path.rsplit("/", 1)[-1])
        elif path == DEVICES_PATH + "delete":
            user_id = data["userId"]
            self.devices[user_id] = [
                d for d in self.devices.get(user_id, []) if d["hwid"] != data["hwid"]
            ]
        else:
            return httpx.Response(404)
        listed = self.devices.get(user_id, [])
        return httpx.Response(200, json={"response": {"devices": listed, "total": len(listed)}})

    def add_device(self, user_id: int, hwid: str, platform: str = "Android") -> None:
        moment = datetime.now(UTC).isoformat()
        self.devices.setdefault(user_id, []).append(
            {
                "hwid": hwid,
                "userId": user_id,
                "platform": platform,
                "deviceModel": "Example Phone",
                "createdAt": moment,
                "updatedAt": moment,
            }
        )


async def seed(shop: Shop) -> None:
    """Panel URL and token of the standard shop; the fake panel with devices."""
    shop.remnawave = DevicePanel()
    shop.ctx.panel_transport = httpx.MockTransport(shop.remnawave.handle)

    def store() -> None:
        Configuration(shop.ctx.db).update(
            {"remnawave_base_url": PANEL_URL, "remnawave_api_token": PANEL_TOKEN}
        )

    await shop.ctx.run(store)


async def add_device(shop: Shop, subscription_id: str, hwid: str) -> None:
    """The panel now lists a device of the subscription.

    A subscription the worker has not provisioned yet gets its panel user here, as if the
    provisioning job had run: the fake panel creates the user and the subscription row keeps
    its numeric id, as `Provisioning` writes it.
    """
    panel = shop.remnawave
    assert isinstance(panel, DevicePanel), "the panel seed replaces the fake panel"

    def bind() -> int:
        with shop.ctx.transaction() as session:
            sub = session.scalar(
                select(Subscription).where(Subscription.id == subscription_id).with_for_update()
            )
            assert sub is not None, f"no subscription {subscription_id}"
            if sub.panel_user_id is None:
                user_id = max(panel.users, default=0) + 1
                panel.users[user_id] = {"id": user_id, "username": f"example_{user_id}"}
                sub.panel_user_id = user_id
            return sub.panel_user_id

    user_id = await shop.ctx.run(bind)
    panel.add_device(user_id, hwid)


async def panel_fault(shop: Shop, fault: str | None) -> None:
    """The fake panel's device endpoints answer 503 (`down`), data that fails the checks
    (`review`) or normally (`None`)."""
    panel = shop.remnawave
    assert isinstance(panel, DevicePanel), "the panel seed replaces the fake panel"
    panel.fail_devices, panel.odd_devices = fault == "down", fault == "review"


async def sync_requests(shop: Shop) -> list[str]:
    """Subscription ids with a queued sync of their current version, one entry per job."""

    def read() -> list[str]:
        with shop.ctx.transaction() as session:
            rows = session.execute(
                select(Job.payload["subscription_id"].as_string())
                .join(Subscription, Subscription.id == Job.payload["subscription_id"].as_string())
                .where(
                    Job.kind.in_(SYNC_KINDS),
                    Job.state.in_(LIVE_STATES),
                    Job.payload["version"].as_integer() == Subscription.version,
                )
                .order_by(Job.available_at, Job.id)
            )
            return [subscription_id for (subscription_id,) in rows]

    return await shop.ctx.run(read)
