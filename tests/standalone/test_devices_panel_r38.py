"""Devices, link reset and the card's panel lines on standalone: rules of the old bot's tests.

The old Telegram app checked them in tests/port_reference/test_v7_device_parity.py and
test_v11_bot_features.py against the engine; here they run on the standalone ports (row 3.8, 4a):

- a confirmed unlink or link reset queues once and writes nothing to the panel; the worker reads
  the panel user (and its devices) before every write, and the paid term stays as it was;
- the panel down when the unlink is confirmed: nothing is queued, `TemporaryFailure` (the core
  tells the customer, tests/core/screens/test_unlink_panel_r38.py); the panel's data on review:
  nothing is queued, `Conflict` code panel_review_required (review of 7198499);
- a device selection that changes between the bot's check and the engine's lock queues nothing;
- the card's traffic is the panel's last report: an observed zero is zero, no report is unknown;
- the card of a subscription whose tariff left the catalog offers no tariff change.

All data is made up.
"""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from core.screens.fixture import LIMITED_SID, NOW, Fixture
from core.screens.runner import open_world, play
from sqlalchemy import select

from shop_bot.standalone.store import COMMERCE_KEY
from vless_shopbot_core.errors import Conflict, DomainError, NotFound, TemporaryFailure
from vless_shopbot_core.models import TgUser
from vless_shopbot_core.testing.contracts._support import customer, key
from vless_shopbot_infrastructure.db import Device as DeviceRow
from vless_shopbot_infrastructure.db import (
    DeviceUnlink,
    Job,
    PanelObservation,
    Product,
    Setting,
    StaffRole,
)
from vless_shopbot_infrastructure.db import Subscription as SubscriptionRow

from .hooks.store import OWNER_TG_ID
from .screens.backend import StandaloneScreens
from .test_store_devices import DevicesPanel
from .test_store_new_link import production_commerce

HWIDS = ["example-hwid-1", "example-hwid-2"]


class WorkerPanel(DevicesPanel):
    """`DevicesPanel` that also deletes HWID devices and can be switched off."""

    def __init__(self) -> None:
        super().__init__()
        self.down = False
        self.odd = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/")
        if self.down:
            self.calls.append((request.method, path, None))
            return httpx.Response(503)
        if self.odd and request.method == "GET" and path.startswith("users/"):
            # A panel user the engine cannot verify: reconcile reports panel_review_required.
            self.calls.append((request.method, path, None))
            return httpx.Response(200, json={"response": {"id": "example-not-a-user"}})
        if request.method == "POST" and path == "hwid/devices/delete":
            data = json.loads(request.content)
            self.calls.append((request.method, path, data))
            listed = self.hwids.get(int(data["userId"]), [])
            self.hwids[int(data["userId"])] = [d for d in listed if d["hwid"] != data["hwid"]]
            remaining = self.hwids[int(data["userId"])]
            return httpx.Response(200, json={"response": {"devices": remaining, "total": 0}})
        return super().handle(request)


async def _provisioned(h):
    """A provisioned trial with two panel devices, on the production `Commerce`."""
    s = await h.new_shop()
    shop = h.shop(s)
    panel = WorkerPanel()
    commerce = production_commerce(shop, panel)
    shop.ctx.extra[COMMERCE_KEY] = commerce
    with shop.db.transaction() as session:
        marker = session.get(Setting, "application_instance")
        marker.value = {"id": s.shop_id, "source": "sqlite-reviewed-empty-commerce"}
        session.add(Setting(key="production_admission", value={"scope_id": s.shop_id}))
    b = h.backends(s)
    # The worker tells the shop's owner about an unlink: the owner has an account.
    owner = await b.customers.touch(s, TgUser(id=OWNER_TG_ID, first_name="Владелец"), None)
    with shop.db.transaction() as session:
        session.add(StaffRole(account_id=int(owner.id), role="owner", granted_by=int(owner.id)))
    c = await customer(h, s)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))
    commerce.provisioning.run_jobs()
    (user,) = panel.users.values()
    panel.add(user["id"], HWIDS[0], "Example Phone")
    panel.add(user["id"], HWIDS[1], "Example Laptop")
    return s, shop, panel, commerce, b, c, trial, user["id"]


def _expiry(shop, sid):
    with shop.db.transaction() as session:
        return session.get(SubscriptionRow, sid).expires_at


def _jobs(shop, kind):
    with shop.db.transaction() as session:
        return [
            (job.id, job.state)
            for job in session.scalars(select(Job).where(Job.kind == kind).order_by(Job.id))
        ]


def _unlinks(shop):
    with shop.db.transaction() as session:
        return len(list(session.scalars(select(DeviceUnlink))))


def _writes(calls):
    return [(method, path) for method, path, _ in calls if method != "GET"]


def _assert_preflighted(calls, user_id, *, devices: bool):
    """Every panel write of the worker follows a fresh read of the user (and its devices)."""
    previous = -1
    writes = [i for i, (method, _, _) in enumerate(calls) if method != "GET"]
    assert writes, calls
    for index in writes:
        reads = [(m, p) for m, p, _ in calls[previous + 1 : index]]
        assert ("GET", f"users/{user_id}") in reads, calls
        if devices:
            assert ("GET", f"hwid/devices/{user_id}") in reads, calls
        previous = index


@pytest.mark.parametrize("bulk", [False, True], ids=["individual", "bulk"])
async def test_confirmed_unlink_queues_once_then_the_worker_preflights(standalone_harness, bulk):
    s, shop, panel, commerce, b, c, trial, user_id = await _provisioned(standalone_harness)
    expiry = _expiry(shop, trial.id)
    chosen = HWIDS if bulk else HWIDS[:1]
    confirmation = key(s)
    before = len(panel.calls)
    for _ in range(2):
        # A second tap of the same confirmation is the same request.
        assert await b.panel.remove_devices(s, trial, chosen, bulk, confirmation) == "pending"
    # The confirmation reads the panel, never writes to it.
    assert _writes(panel.calls[before:]) == []
    queued = _jobs(shop, "device_revoke")
    assert len(queued) == len(chosen) and all(state == "pending" for _, state in queued)
    assert _unlinks(shop) == 0
    assert _expiry(shop, trial.id) == expiry

    worker = len(panel.calls)
    assert commerce.provisioning.run_jobs() == len(queued)
    calls = panel.calls[worker:]
    _assert_preflighted(calls, user_id, devices=True)
    assert _writes(calls) == [("POST", "hwid/devices/delete")] * len(chosen)
    assert {path for _, path, _ in calls} <= {
        f"users/{user_id}",
        f"hwid/devices/{user_id}",
        "hwid/devices/delete",
    }
    assert all(state == "done" for _, state in _jobs(shop, "device_revoke"))
    assert _unlinks(shop) == len(chosen)
    assert _expiry(shop, trial.id) == expiry
    left = {d["hwid"] for d in panel.hwids[user_id]}
    assert left == set(HWIDS) - set(chosen)


async def test_link_reset_queues_once_then_the_worker_preflights(standalone_harness):
    s, shop, panel, commerce, b, c, trial, user_id = await _provisioned(standalone_harness)
    expiry = _expiry(shop, trial.id)
    with shop.db.transaction() as session:
        old_url = session.get(SubscriptionRow, trial.id).connection_url
    request = key(s)
    before = len(panel.calls)
    for _ in range(2):
        await b.subscriptions.request_new_link(s, c.id, trial.id, request)
    assert _writes(panel.calls[before:]) == []
    queued = _jobs(shop, "credential_rotate")
    assert [state for _, state in queued] == ["pending"]
    assert _expiry(shop, trial.id) == expiry

    worker = len(panel.calls)
    assert commerce.provisioning.run_jobs() == 1
    calls = panel.calls[worker:]
    _assert_preflighted(calls, user_id, devices=False)
    assert _writes(calls) == [("POST", f"users/{user_id}/actions/revoke")]
    assert [state for _, state in _jobs(shop, "credential_rotate")] == ["done"]
    assert _expiry(shop, trial.id) == expiry
    with shop.db.transaction() as session:
        assert session.get(SubscriptionRow, trial.id).connection_url != old_url
    assert _unlinks(shop) == 0


async def test_panel_down_at_confirmation_submits_no_unlink(standalone_harness):
    s, shop, panel, commerce, b, c, trial, user_id = await _provisioned(standalone_harness)
    panel.down = True
    before = len(panel.calls)
    # The port's temporary error (ports.py); the core shows `devices_panel_unavailable`.
    with pytest.raises(TemporaryFailure):
        await b.panel.remove_devices(s, trial, HWIDS[:1], False, key(s))
    assert _writes(panel.calls[before:]) == []
    assert _jobs(shop, "device_revoke") == []
    assert _unlinks(shop) == 0
    # Back up: the same choice goes through.
    panel.down = False
    assert await b.panel.remove_devices(s, trial, HWIDS[:1], False, key(s)) == "pending"
    assert len(_jobs(shop, "device_revoke")) == 1


async def test_panel_data_on_review_at_confirmation_submits_no_unlink(standalone_harness):
    """Not an outage: `Conflict` code panel_review_required, nothing sent (review of 7198499)."""
    s, shop, panel, commerce, b, c, trial, user_id = await _provisioned(standalone_harness)
    panel.odd = True
    before = len(panel.calls)
    with pytest.raises(Conflict) as refused:
        await b.panel.remove_devices(s, trial, HWIDS[:1], False, key(s))
    assert refused.value.code == "panel_review_required"
    assert _writes(panel.calls[before:]) == []
    assert _jobs(shop, "device_revoke") == []
    assert _unlinks(shop) == 0


async def test_a_selection_changed_before_the_lock_queues_nothing(standalone_harness, monkeypatch):
    from vless_shopbot_infrastructure.customer_operations import CustomerOperations

    s, shop, panel, commerce, b, c, trial, user_id = await _provisioned(standalone_harness)
    expiry = _expiry(shop, trial.id)
    original = CustomerOperations.revoke_devices
    raced = []

    def race(self, account_id, sid, device_ids, *args, **kwargs):
        # The store checked generation 1; before the engine locks, the device comes back as 2.
        with shop.db.transaction() as session:
            device = session.get(DeviceRow, device_ids[0])
            assert device.generation == kwargs["expected_generations"][device.id]
            device.generation += 1
        raced.append(device_ids)
        return original(self, account_id, sid, device_ids, *args, **kwargs)

    monkeypatch.setattr(CustomerOperations, "revoke_devices", race)
    before = len(panel.calls)
    with pytest.raises(DomainError) as refused:
        await b.panel.remove_devices(s, trial, HWIDS[:1], False, key(s))
    assert refused.value.code == "device_selection_changed"
    assert "изменился" in refused.value.message
    assert len(raced) == 1
    assert _writes(panel.calls[before:]) == []
    assert _jobs(shop, "device_revoke") == []
    assert _unlinks(shop) == 0
    assert _expiry(shop, trial.id) == expiry


# The card's panel lines (store/card.py)


def _report(shop, sid, resource, traffic, observed):
    with shop.db.transaction() as session:
        session.add(
            PanelObservation(
                subscription_id=sid,
                kind="user",
                resource_id=resource,
                status="ACTIVE",
                traffic_bytes=traffic,
                traffic_limit_bytes=None,
                observed_at=observed,
            )
        )


async def test_card_traffic_is_the_last_report_and_zero_stays_zero(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    shop = h.shop(s)
    b = h.backends(s)
    c = await customer(h, s)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))
    assert b.extras is not None
    unknown = await b.extras.subscription_extras(s, c.id, trial.id)
    assert unknown.traffic_bytes is None and unknown.observed_at is None
    _report(shop, trial.id, "example:old", 5 * 1024**3, NOW - timedelta(hours=2))
    _report(shop, trial.id, "example:new", 0, NOW - timedelta(minutes=5))
    zero = await b.extras.subscription_extras(s, c.id, trial.id)
    assert zero.traffic_bytes == 0 and zero.observed_at == NOW - timedelta(minutes=5)
    # A report whose traffic the panel did not give stays unknown, not zero.
    _report(shop, trial.id, "example:newest", None, NOW)
    newest = await b.extras.subscription_extras(s, c.id, trial.id)
    assert newest.traffic_bytes is None and newest.observed_at == NOW
    other = await customer(h, s)
    with pytest.raises(NotFound):
        await b.extras.subscription_extras(s, other.id, trial.id)


# The card of a tariff that left the catalog (test_v7_device_parity.py)


async def test_card_of_a_retired_tariff_offers_no_tariff_change(standalone_postgres):
    backend = StandaloneScreens(standalone_postgres)
    try:
        world = await open_world(backend, Fixture())
        try:
            with backend.harness.shop(world.scope).db.transaction() as session:
                session.get(Product, "standard").available = False
            recorded = await play(world, (("send", "/subscriptions"), ("press", "Стандартный")))
            card = [c for c in recorded[-1]["calls"] if c["method"] in ("send", "edit")][-1]
            labels = [cell["text"] for row in card["keyboard"] for cell in row]
            assert card["text"].startswith("<b>Стандартный</b>"), card["text"]
            assert any("Продлить" in label for label in labels)
            assert not any("Повысить" in label or "Понизить" in label for label in labels)
            assert not any("Докупить" in label for label in labels)
            for action in ("upgrade", "downgrade"):
                recorded = await play(world, (("callback", f"a:{action}:{LIMITED_SID}"),))
                screen = [c for c in recorded[-1]["calls"] if c["method"] in ("send", "edit")][-1]
                assert "Нет доступных тарифов." in screen["text"], (action, screen["text"])
        finally:
            await world.close()
    finally:
        backend.close()


async def _direct(h):
    """A contract shop: no panel provider, so an unlink deletes on the panel directly."""
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))
    await h.add_device(s, trial.id, HWIDS[0])
    return s, h.shop(s), b, trial


@pytest.mark.parametrize(
    ("fault", "error", "code"),
    [("down", TemporaryFailure, None), ("review", Conflict, "panel_review_required")],
)
async def test_a_direct_unlink_sends_nothing_to_a_panel_it_cannot_read(
    standalone_harness, fault, error, code
):
    s, shop, b, trial = await _direct(standalone_harness)
    await standalone_harness.panel_fault(s, fault)
    before = len(shop.remnawave.calls)
    with pytest.raises(error) as refused:
        await b.panel.remove_devices(s, trial, HWIDS[:1], False, key(s))
    assert getattr(refused.value, "code", None) == code
    assert [c for c in shop.remnawave.calls[before:] if c[0] != "GET"] == []


async def test_a_direct_unlink_the_panel_fails_after_sending_is_on_review(standalone_harness):
    """The delete went out and the panel then failed: not «не отправлена», the outcome
    "review" («Повторный запрос не отправляйте»)."""
    s, shop, b, trial = await _direct(standalone_harness)
    panel = shop.remnawave

    def failing_delete(request: httpx.Request) -> httpx.Response:
        answer = panel.handle(request)
        return httpx.Response(503) if request.url.path.endswith("/delete") else answer

    shop.ctx.panel_transport = httpx.MockTransport(failing_delete)
    assert await b.panel.remove_devices(s, trial, HWIDS[:1], False, key(s)) == "review"
    assert any(c[1].endswith("/delete") for c in panel.calls)
