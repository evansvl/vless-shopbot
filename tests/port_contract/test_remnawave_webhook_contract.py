"""Signed Remnawave webhook intake (PanelEvents.accept) admits only valid events for own identities (ported from shipap tests/contract/test_remnawave_callback_router.py and test_remna_membership.py at cbcea3b).

shipap tested a sunrise_api relay: it verified the Remnawave signature, asked an isolated test
backend over a signed "membership probe" whether a user or node belonged to the test scope, and
forwarded the raw event to the primary and/or isolated backend. Our build has no sunrise_api, no
relay and no probe: the Flask route /remnawave-webhook (src/shop_bot/web/routes/webhooks.py) hands
the raw body to vless_shopbot_infrastructure.panel_events.PanelEvents.accept, which verifies, filters by
own identity and stores a PanelEvent. The scenarios are ported against PanelEvents.accept:

- invalid provider events (signature, stale, duplicate keys, oversize, timestamp format, identity
  format) are rejected before storage is touched; kept, "never forwards" became "never opens a
  transaction";
- the hwid event whose nested device owner disagrees is rejected; the agreeing one reaches the
  ownership lookup;
- service events are ignored without storage (shipap: forwarded only to primary);
- node events: an unadmitted node is ignored, an admitted one is stored; with a scoped runtime
  policy only the scope's nodes pass (shipap test_remna_membership node probe);
- user events: only the exact registered 3.4_id binding of a scoped subscription is stored
  (shipap test_remna_membership user probe).

Dropped: probe request/response signing and attestation, primary/isolated forwarding, retry on
probe failure, admission-file drift, "failed own binding is a probe failure, not a negative" (our
build has a single backend and ignores an event whose binding does not match), and
test_subscription_panel_freshness_contract.py (sunrise_api.schemas.SubscriptionDto has no
equivalent in our build). Storage is a fake in-memory db except for one optional PostgreSQL test
that follows tests/test_port_postgres.py and skips without SHOPBOT_TEST_POSTGRES_URL. No HTTP.
"""

import hashlib
import hmac
import json
import os
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url

from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.db import Database, PanelEvent, now
from vless_shopbot_infrastructure.panel_events import PanelEvents

SECRET = "synthetic-remna-signing-key-" + "x" * 32
NODE = "32345678-1234-1234-1234-123456789abc"
OTHER_NODE = "42345678-1234-1234-1234-123456789abc"
API_HOST = "panel.example.test"


def stamp(moment=None):
    return (moment or now()).replace(microsecond=0).isoformat()


def event(kind="user.modified", identifier=432, when=None):
    data = {
        "id": identifier,
        "email": "unknown-private@example.invalid",
        "username": "private_customer",
    }
    if kind.startswith("node."):
        data = {"uuid": identifier, "name": "private node"}
    return json.dumps(
        {"event": kind, "scope": kind.split(".")[0], "timestamp": when or stamp(), "data": data}
    ).encode()


def headers(raw, when=None):
    if when is None:
        when = json.loads(raw)["timestamp"]
    return {
        "X-Remnawave-Timestamp": when,
        "X-Remnawave-Signature": hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest(),
    }


def settings(**overrides):
    return SimpleNamespace(
        **(
            dict(
                panel_webhook_test_authorized=True,
                panel_webhook_secret=SECRET,
                panel_webhook_max_bytes=262144,
                panel_webhook_max_age_seconds=300,
                panel_test_node_uuids=[NODE],
                panel_test_user_ids=(),
            )
            | overrides
        )
    )


class Session:
    """Records statements; answers ownership reads from `rows`, inserts with a new id."""

    def __init__(self, sub=None, rows=None):
        self.sub, self.rows, self.inserts = sub, rows or {}, []

    def scalar(self, statement):
        if getattr(statement, "is_insert", False):
            self.inserts.append(statement.compile(dialect=postgresql.dialect()).params)
            return "synthetic-event-id"
        return self.sub

    def get(self, model, identifier, **_kwargs):
        return self.rows.get((model.__name__, identifier))


class FakeDb:
    def __init__(self, session=None):
        self.session, self.opened = session or Session(), 0

    @contextmanager
    def transaction(self):
        self.opened += 1
        yield self.session


class Scope:
    def __init__(self, nodes=(NODE,)):
        self.scope = SimpleNamespace(
            scope_id="synthetic-scope", panel=SimpleNamespace(node_uuids=tuple(nodes))
        )
        self.current, self.checked = 0, []

    def require_current(self, _session):
        self.current += 1

    def require_subscription_in(self, _session, subscription):
        self.checked.append(subscription.panel_user_id)


class Panel:
    contract = "3.4_id"
    api_host = API_HOST

    def __init__(self, nodes=(NODE, OTHER_NODE), scoped=None):
        self.nodes = set(nodes)
        self.registered = []
        if scoped is not None:
            self.scoped_runtime_policy = scoped

    def register_test_binding(self, binding, **kwargs):
        self.registered.append((dict(binding), kwargs))


def events(db=None, panel=None, **overrides):
    return PanelEvents(
        db or FakeDb(), panel or Panel(), settings(**overrides), notifications=object()
    )


@pytest.mark.parametrize(
    "failure",
    ["signature", "stale", "duplicate", "oversize", "timestamp_format", "identity_format"],
)
def test_invalid_provider_event_never_reaches_storage(failure):
    raw = event()
    signed = headers(raw)
    if failure == "signature":
        signed["X-Remnawave-Signature"] = "0" * 64
    if failure == "stale":
        old = stamp(now() - timedelta(days=1))
        raw = event(when=old)
        signed = headers(raw)
    if failure == "duplicate":
        raw = b'{"event":"user.modified","event":"node.disabled"}'
        signed = headers(raw, when=stamp())
    if failure == "oversize":
        raw = b"x" * 262145
        signed = headers(raw, when=stamp())
    if failure == "timestamp_format":
        raw = event(when="malformed-time")
        signed = headers(raw)
    if failure == "identity_format":
        raw = event(identifier="private-user-name")
        signed = headers(raw)
    db = FakeDb()
    with pytest.raises(DomainError) as error:
        events(db).accept(raw, signed)
    assert error.value.status in {400, 401, 413}
    assert db.opened == 0


def test_signed_event_requires_matching_timestamp_header():
    raw = event()
    db = FakeDb()
    with pytest.raises(DomainError):
        events(db).accept(raw, headers(raw, when=stamp(now() - timedelta(seconds=1))))
    assert db.opened == 0


def test_webhook_intake_is_closed_until_authorized():
    raw = event()
    db = FakeDb()
    with pytest.raises(DomainError) as error:
        events(db, panel_webhook_test_authorized=False).accept(raw, headers(raw))
    assert error.value.status == 404 and db.opened == 0


@pytest.mark.parametrize("device_user_id", [432, 999])
def test_hwid_nested_user_identity_must_agree_before_lookup(device_user_id):
    when = stamp()
    raw = json.dumps(
        {
            "event": "user_hwid_devices.added",
            "scope": "user_hwid_devices",
            "timestamp": when,
            "data": {
                "user": {"id": 432},
                "hwidUserDevice": {
                    "userId": device_user_id,
                    "hwid": "private-hwid",
                    "createdAt": when,
                },
            },
        }
    ).encode()
    db = FakeDb()
    if device_user_id == 432:
        # Identity agrees: the event reaches the ownership lookup; nobody owns user 432 here.
        assert events(db).accept(raw, headers(raw)) == {"status": "ignored"}
        assert db.opened == 1 and db.session.inserts == []
    else:
        with pytest.raises(DomainError) as error:
            events(db).accept(raw, headers(raw))
        assert error.value.status == 400 and db.opened == 0


def test_service_event_is_ignored_without_storage():
    raw = event("service.status")
    db = FakeDb()
    assert events(db).accept(raw, headers(raw)) == {"status": "ignored"}
    assert db.opened == 0


@pytest.mark.parametrize(
    "node, configured, expected",
    [
        (NODE, [NODE], "accepted"),
        (OTHER_NODE, [NODE], "ignored"),
        ("52345678-1234-1234-1234-123456789abc", [NODE], "ignored"),
    ],
)
def test_node_event_is_stored_only_for_admitted_node(node, configured, expected):
    raw = event("node.disabled", node)
    db = FakeDb()
    result = events(db, panel_test_node_uuids=configured).accept(raw, headers(raw))
    assert result == {"status": expected}
    if expected == "accepted":
        (params,) = db.session.inserts
        assert params["kind"] == "node.disabled" and params["panel_user_id"] is None
        assert params["payload"] == {"timestamp": json.loads(raw)["timestamp"], "node_uuid": NODE}
        assert params["event_key"] == "remnawave:" + hashlib.sha256(raw).hexdigest()
        assert b"private node" not in json.dumps(params["payload"]).encode()
    else:
        assert db.session.inserts == []


def test_scoped_node_event_uses_current_admission_not_unmapped_nodes():
    scoped = Scope(nodes=(NODE,))
    panel = Panel(scoped=scoped)
    db = FakeDb()
    service = events(db, panel, panel_test_node_uuids=[NODE, OTHER_NODE])
    admitted, unrelated = event("node.disabled", NODE), event("node.disabled", OTHER_NODE)
    assert service.accept(admitted, headers(admitted)) == {"status": "accepted"}
    assert service.accept(unrelated, headers(unrelated)) == {"status": "ignored"}
    assert scoped.current == 2
    assert len(db.session.inserts) == 1


def _scoped_user(binding_user_id):
    sub = SimpleNamespace(
        id="sub",
        account_id=1,
        panel_user_id=123,
        environment="scoped_live",
        short_uuid="a" * 24,
        connection_url="https://subscription.example.test/" + "a" * 24,
    )
    value = {
        "origin": "new_test_identity",
        "contract": "3.4_id",
        "subscription_id": "sub",
        "environment": "scoped_live",
        "panel_host": API_HOST,
        "telegram_id": "70000000000000001",
        "account_id": "1",
        "connection_url": sub.connection_url,
        "binding": {"user_id": binding_user_id, "short_uuid": "a" * 24},
    }
    rows = {
        ("Setting", "panel_test:sub"): SimpleNamespace(value=value),
        ("Account", 1): SimpleNamespace(id=1),
    }
    return Session(sub, rows)


def test_user_event_requires_exact_scoped_binding(monkeypatch):
    monkeypatch.setattr(
        "vless_shopbot_infrastructure.panel_events.registered_owner", lambda *_args: True
    )
    scoped = Scope()
    panel = Panel(scoped=scoped)
    db = FakeDb(_scoped_user("123"))
    raw = event(identifier=123)
    assert events(db, panel).accept(raw, headers(raw)) == {"status": "accepted"}
    assert scoped.checked == [123]
    (params,) = db.session.inserts
    assert params["panel_user_id"] == 123 and params["subscription_id"] == "sub"
    assert params["payload"] == {"timestamp": json.loads(raw)["timestamp"], "user_id": "123"}
    assert panel.registered[0][0]["user_id"] == "123"


def test_user_event_with_foreign_binding_is_not_stored(monkeypatch):
    monkeypatch.setattr(
        "vless_shopbot_infrastructure.panel_events.registered_owner", lambda *_args: True
    )
    scoped = Scope()
    panel = Panel(scoped=scoped)
    db = FakeDb(_scoped_user("999"))
    raw = event(identifier=123)
    assert events(db, panel).accept(raw, headers(raw)) == {"status": "ignored"}
    assert db.session.inserts == [] and panel.registered == []


@pytest.fixture
def postgres():
    configured = os.environ.get("SHOPBOT_TEST_POSTGRES_URL")
    if not configured:
        pytest.skip("Set SHOPBOT_TEST_POSTGRES_URL to a disposable shopbot_test_* database.")
    url = make_url(configured)
    if url.get_backend_name() != "postgresql" or not (url.database or "").startswith(
        "shopbot_test_"
    ):
        pytest.fail(
            "Refusing to run destructive test cleanup outside a disposable shopbot_test_* database."
        )
    schema = "test_" + uuid4().hex
    root = create_engine(url, hide_parameters=True)
    with root.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(
        url.update_query_dict({"options": f"-csearch_path={schema}"}), hide_parameters=True
    )
    try:
        yield engine
    finally:
        engine.dispose()
        with root.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        root.dispose()


def test_admitted_node_event_is_stored_once_in_postgres(postgres):
    from vless_shopbot_infrastructure.migrations import upgrade

    upgrade(postgres)
    db = Database(postgres.url)
    try:
        service = events(db)
        raw = event("node.disabled", NODE)
        assert service.accept(raw, headers(raw)) == {"status": "accepted"}
        assert service.accept(raw, headers(raw)) == {"status": "duplicate"}
        with db.transaction() as session:
            rows = session.scalars(select(PanelEvent)).all()
            assert len(rows) == 1
            assert rows[0].kind == "node.disabled" and rows[0].state == "pending"
            assert rows[0].payload == {
                "timestamp": json.loads(raw)["timestamp"],
                "node_uuid": NODE,
            }
    finally:
        db.engine.dispose()
