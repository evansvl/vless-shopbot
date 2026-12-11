"""Shared `panel28_workflow` fixture: real Commerce, provisioning worker and customer operations over a
scripted Remnawave 2.8 double (ported from shipap tests/integration/test_panel_28_workflows.py at cbcea3b).

It keeps the source workflow tests about device revoke and link rotation, which check the engine
through the fixture (moved out of port_reference in row 3.8: they need no old bot).

Adapted: shipap's isolated_database (PostgreSQL only) is replaced by the one in engine_fixtures.py
(SQLite in a tmp_path subfolder, a disposable PostgreSQL schema when SHOPBOT_TEST_POSTGRES_URL is set).
SQUAD, new_job and panel_response are private copies of the helpers in shipap
tests/integration/test_panel_auto_provisioning.py; accept_test_legal comes from shipap
tests/legal_fixture.py without its database-name assertion (our test databases are named differently).
SyntheticSettings gets the validation-only database URL, not the live engine URL. All HTTP goes through
httpx.MockTransport, Redis through fakeredis.
Dropped from the source file: the canonical e-mail merge, verified e-mail unlink, imported/foreign
origin snapshots, idle reconcile and node snapshot tests: they are about account linking and panel
event reconciliation, not about the device and rotation flows these fixtures exist for.
"""

import json
from contextlib import contextmanager
from datetime import timedelta
from uuid import uuid4

import fakeredis
import httpx
import pytest
from engine_fixtures import SYNTHETIC_DATABASE_URL, SyntheticSettings, isolated_database
from sqlalchemy import select

from vless_shopbot_infrastructure.accounts import Accounts
from vless_shopbot_infrastructure.commerce import Commerce
from vless_shopbot_infrastructure.customer_operations import CustomerOperations
from vless_shopbot_infrastructure.db import (
    Account,
    Device,
    DeviceUnlink,
    Job,
    Setting,
    Subscription,
    now,
)
from vless_shopbot_infrastructure.panel import RemnawaveTest
from vless_shopbot_infrastructure.panel_events import PanelEvents
from vless_shopbot_infrastructure.provisioning import Provisioning
from vless_shopbot_infrastructure.security import RateGuard

TG = "70000000000000001"
NODE = "20000000-0000-4000-8000-000000000003"
# shipap tests/integration/test_panel_auto_provisioning.py
SQUAD = "20000000-0000-4000-8000-000000000002"


def new_job(db, account_id, *, subscription_id=None, **overrides):
    """shipap tests/integration/test_panel_auto_provisioning.py: a pending provision job."""
    with db.transaction() as session:
        if subscription_id is None:
            subscription = Subscription(
                devices_limit=4, account_id=account_id, expires_at=now() + timedelta(days=30)
            )
            session.add(subscription)
            session.flush()
        else:
            subscription = session.get(Subscription, subscription_id)
        payload = (
            dict(
                subscription_id=subscription.id,
                version=subscription.version,
                expires_at=subscription.expires_at.isoformat(),
                devices_limit=subscription.devices_limit,
                environment=subscription.environment,
                panel_object_type="internal_squad",
                internal_squad_uuid=SQUAD,
            )
            | overrides
        )
        job = Job(key=str(uuid4()), kind="provision", account_id=account_id, payload=payload)
        session.add(job)
        session.flush()
        return subscription.id, job.id


def panel_response(body):
    """shipap tests/integration/test_panel_auto_provisioning.py: the user a 2.8 panel returns."""
    return dict(
        uuid=body["uuid"],
        shortUuid=body["shortUuid"],
        username=body["username"],
        expireAt=body["expireAt"],
        hwidDeviceLimit=body["hwidDeviceLimit"],
        activeInternalSquads=[{"uuid": SQUAD}],
        status="ACTIVE",
        subscriptionUrl="https://derived.example.test/subscription/" + body["shortUuid"],
    )


def accept_test_legal(commerce, account_id):
    """shipap tests/legal_fixture.py: explicit synthetic consent before the purchase checks."""
    documents = [
        {"document_type": "offer", "version": "fixture-v6", "url": "https://example.test/offer"},
        {
            "document_type": "privacy",
            "version": "fixture-v6",
            "url": "https://example.test/privacy",
        },
    ]
    commerce.legal.configure(
        None, documents, "Явная подготовка синтетического теста", only_if_missing=True
    )
    commerce.accept_legal(account_id, commerce.legal.public()["documents"], "website", "checkout")


@contextmanager
def panel28_workflow_context(tmp_path):
    """The fixture body, also wrapped by other tests."""
    folder = tmp_path / "panel28"
    folder.mkdir()
    with isolated_database(folder) as db:
        state = {"user": None, "devices": [], "calls": [], "lose_rotation": False}

        def handler(request):
            state["calls"].append((request.method, request.url.path))
            hook = state.pop("next_read_hook", None) if request.method == "GET" else None
            if hook:
                hook(request)
            if request.url.path.startswith("/api/nodes/"):
                return (
                    httpx.Response(503)
                    if state.get("node_error")
                    else httpx.Response(
                        200,
                        json={
                            "response": {
                                "uuid": NODE,
                                "name": "Тестовый узел",
                                "isConnected": True,
                                "isDisabled": False,
                                "countryCode": "DE",
                            }
                        },
                    )
                )
            if request.url.path.endswith("/actions/revoke"):
                body = json.loads(request.content)
                if not body["revokeOnlyPasswords"]:
                    state["user"]["shortUuid"] = body["shortUuid"]
                    state["user"]["subscriptionUrl"] = (
                        "https://derived.example.test/subscription/" + body["shortUuid"]
                    )
                state["user"]["subRevokedAt"] = now().isoformat()
                if state["lose_rotation"]:
                    state["lose_rotation"] = False
                    raise httpx.ReadTimeout("synthetic accepted rotation")
            elif request.url.path == "/api/hwid/devices/delete":
                body = json.loads(request.content)
                assert body["userUuid"] == state["user"]["uuid"]
                state["devices"] = [
                    item for item in state["devices"] if item["hwid"] != body["hwid"]
                ]
            elif request.method == "POST":
                state["user"] = panel_response(json.loads(request.content)) | {
                    "id": 123,
                    "userTraffic": {"usedTrafficBytes": 42},
                    "trafficLimitBytes": 0,
                    "subRevokedAt": None,
                }
            if request.url.path.startswith("/api/hwid/devices/"):
                result = {"devices": state["devices"], "total": len(state["devices"])}
            else:
                result = state["user"]
            return (
                httpx.Response(200, json={"response": result})
                if result is not None
                else httpx.Response(404)
            )

        panel = RemnawaveTest(
            base_url="https://panel.example.test",
            token="synthetic-token",  # noqa: S106 - mock HTTP only
            contract="2.8_uuid",
            authorized=True,
            allowed_hosts={"panel.example.test"},
            allowed_squads={SQUAD},
            allowed_nodes={NODE},
            auto_test_telegram_ids={TG},
            transport=httpx.MockTransport(handler),
        )
        worker = Provisioning(db, panel)
        with db.transaction() as tx:
            tx.add(Account(id=301, telegram_id=int(TG)))
        sid, _ = new_job(db, 301)
        assert worker.run_jobs() == 1
        config = SyntheticSettings(
            _env_file=None,
            local_test=True,
            database_url=SYNTHETIC_DATABASE_URL,
            secret_key="panel28-synthetic-isolated-" * 3,
            panel_test_node_uuids=[NODE],
            email_allowlist=["panel28@example.test"],
            mail_dir=str(tmp_path),
        )
        accounts = Accounts(db, RateGuard(fakeredis.FakeRedis()), config)
        commerce = Commerce(db, local_test=True, panel_provider=panel)
        commerce.accounts = accounts
        accept_test_legal(commerce, 301)
        events = PanelEvents(db, panel, config)
        operations = CustomerOperations(commerce, events)
        state["devices"] = [
            {
                "hwid": "SYNTHETIC-" + str(i),
                "userId": 123,
                "platform": "Android",
                "deviceModel": "Тестовый телефон",
                "createdAt": now().isoformat(),
                "updatedAt": now().isoformat(),
            }
            for i in (1, 2)
        ]
        try:
            yield db, panel, commerce, events, operations, state, sid, accounts
        finally:
            panel.client.close()


@pytest.fixture
def panel28_workflow(tmp_path):
    with panel28_workflow_context(tmp_path) as value:
        yield value


def test_panel28_workflow_inventory_and_bulk_revoke_generations_preserve_paid_expiry(
    panel28_workflow,
):
    db, _, commerce, events, operations, state, sid, _ = panel28_workflow
    assert events.reconcile_owned(sid, initial=True)["status"] == "ok"
    inventory = operations.inventory(301, sid)
    assert inventory["traffic_bytes"] == "42" and inventory["traffic_limit_bytes"] == "0"
    assert len(inventory["devices"]) == 2
    with db.transaction() as tx:
        expiry = tx.get(Subscription, sid).expires_at
    ids = [item["id"] for item in inventory["devices"]]
    job = operations.revoke_devices(301, sid, ids, "own-bulk", confirmed=True)
    assert commerce.provisioning.run_jobs() == 2
    with db.transaction() as tx:
        assert all(tx.get(Device, did).revoked for did in ids)
        assert all(tx.get(Job, jid).state == "done" for jid in job["job_ids"])
        assert len(list(tx.scalars(select(DeviceUnlink)))) == 2
        assert tx.get(Subscription, sid).expires_at == expiry
    assert state["devices"] == []


def test_panel28_workflow_uncertain_rotation_persists_proof_and_never_reposts(panel28_workflow):
    db, _, commerce, _, operations, state, sid, _ = panel28_workflow
    with db.transaction() as tx:
        sub = tx.get(Subscription, sid)
        old = (sub.panel_uuid, sub.short_uuid, sub.expires_at)
    result = operations.rotate_credentials(301, sid, "own-rotation", confirmed=True)
    state["lose_rotation"] = True
    assert commerce.provisioning.run_jobs() == 0
    with db.transaction() as tx:
        job = tx.get(Job, result["job_id"])
        assert job.payload["rotate_started"] is True
        assert job.payload["next_short_uuid"] == state["user"]["shortUuid"]
        job.available_at = now() - timedelta(seconds=1)
    assert commerce.provisioning.run_jobs() == 1
    with db.transaction() as tx:
        sub = tx.get(Subscription, sid)
        record = tx.get(Setting, "panel_test:" + sid).value
        assert sub.panel_uuid == old[0] and sub.expires_at == old[2]
        assert (
            sub.short_uuid
            == record["binding"]["short_uuid"]
            == state["user"]["shortUuid"]
            != old[1]
        )
        assert sub.connection_url == record["connection_url"] == state["user"]["subscriptionUrl"]
    assert (
        sum(
            method == "POST" and path.endswith("/actions/revoke") for method, path in state["calls"]
        )
        == 1
    )


def test_panel28_workflow_rotation_rechecks_origin_before_post(panel28_workflow):
    db, _, commerce, _, operations, state, sid, _ = panel28_workflow
    result = operations.rotate_credentials(301, sid, "race-rotation", confirmed=True)

    def replace_origin(_):
        with db.transaction() as tx:
            record = tx.get(Setting, "panel_test:" + sid)
            record.value = record.value | {"account_id": "999"}

    state["next_read_hook"] = replace_origin
    assert commerce.provisioning.run_jobs() == 0
    with db.transaction() as tx:
        assert tx.get(Job, result["job_id"]).state == "review"
    assert not any(
        method == "POST" and path.endswith("/actions/revoke") for method, path in state["calls"]
    )


def test_panel28_workflow_password_only_rotation_preserves_url_and_proves_marker(panel28_workflow):
    db, _, commerce, _, operations, state, sid, _ = panel28_workflow
    with db.transaction() as tx:
        sub = tx.get(Subscription, sid)
        before = (sub.panel_uuid, sub.short_uuid, sub.connection_url, sub.expires_at)
    result = operations.rotate_credentials(
        301, sid, "password-only", confirmed=True, revoke_only_passwords=True
    )
    assert commerce.provisioning.run_jobs() == 1
    with db.transaction() as tx:
        sub = tx.get(Subscription, sid)
        assert (sub.panel_uuid, sub.short_uuid, sub.connection_url, sub.expires_at) == before
        job = tx.get(Job, result["job_id"])
        assert job.state == "done" and job.payload["before_sub_revoked_at"] is None
    assert state["user"]["subRevokedAt"]


def test_panel28_workflow_generation_race_prevents_device_delete(panel28_workflow):
    db, _, commerce, events, operations, state, sid, _ = panel28_workflow
    assert events.reconcile_owned(sid, initial=True)["status"] == "ok"
    did = operations.inventory(301, sid)["devices"][0]["id"]
    result = operations.revoke_devices(301, sid, [did], "generation-race", confirmed=True)

    def next_generation(_):
        with db.transaction() as tx:
            tx.get(Device, did).generation += 1

    state["next_read_hook"] = next_generation
    assert commerce.provisioning.run_jobs() == 0
    with db.transaction() as tx:
        assert tx.get(Job, result["job_ids"][0]).state == "review"
        assert not tx.get(Device, did).revoked
    assert not any(path == "/api/hwid/devices/delete" for _, path in state["calls"])
