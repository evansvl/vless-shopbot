"""Panel names by spec 5.4 and «Переименовать пользователей панели» (row 2.5, spec 5.6).

- Migration shop_0027 on the fca70ae copy: the bot ID is generated once and kept, old names
  stay, the dry run lists every old-named user.
- A new user made by the production worker gets the spec 5.4 name, tag, `telegramId` and
  description.
- `rw.user.rename` against a fake Remnawave 3.4: happy path, a crash at each panel call and the
  resume, a refusal of the panel, a name held by a foreign user, idempotency and two runners.

All data is made up. Needs `SHOPBOT_TEST_PG_BASE_URL` (and `SHOPBOT_TEST_POSTGRES_URL` for the
fca70ae copy); without them the tests are skipped.
"""

from __future__ import annotations

import importlib.util
import json
import re
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, text
from standalone.conftest import (  # noqa: F401  (fixtures)
    standalone_database,
    standalone_harness,
    standalone_postgres,
)
from standalone.harness import ManualClock
from standalone.test_store_new_link import _production_shop, _row
from test_upgrade_v300 import BOT_CODE_SETTING, assert_preserved, restored, state  # noqa: F401
from test_web import app, login, token  # noqa: F401  (the Flask app fixture)

from shop_bot.port.configuration import Configuration
from shop_bot.standalone import StandaloneContext
from shop_bot.standalone.jobs import stored_record
from shop_bot.standalone.panel import (
    BOT_CODE_KEY,
    LINK_CHANGED_HINT,
    RENAME_ENV,
    RENAME_KIND,
    PanelRename,
    bot_code_in,
    follows_rule,
    rename_record_id,
    rename_service,
)
from vless_shopbot_core.errors import DomainError
from vless_shopbot_core.models import ShopScope
from vless_shopbot_core.testing.contracts._support import customer, key
from vless_shopbot_infrastructure.db import Account, Database, Job, Setting, Subscription
from vless_shopbot_infrastructure.migrations import upgrade
from vless_shopbot_infrastructure.panel_v3 import production_binding_key

PANEL = "https://panel.example"
SUBSCRIPTIONS = "sub.vpn.example"
SQUAD = "11111111-1111-4111-8111-111111111111"
INSTANCE = "example-instance"
ENABLED = {RENAME_ENV: "true"}
MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "src/vless_shopbot_infrastructure/migrations/versions/0027_panel_names.py"
)


class Crash(BaseException):
    """The worker process dies at this point: nothing after it runs."""


class RenamePanel:
    """Fake Remnawave 3.4 with the calls of `rw.user.rename`; thread-safe."""

    def __init__(self) -> None:
        self.users: dict[int, dict] = {}
        self.devices: dict[int, list[dict]] = {}
        self.calls: list[tuple[str, str, object]] = []
        self.crash: tuple[str, str, str] | None = None
        """(method, path pattern, "before" or "after") of the next call that crashes."""
        self.reject_create = False
        self.create_failures = 0
        """`POST users` answers 503 this many more times."""
        self.garble_create = False
        """`POST users` makes the user but answers with a body that does not read right."""
        self.ignore_keys: tuple[str, ...] = ()
        """Fields of `POST users` the panel ignores and generates itself."""
        self.by_name_after_revoke: int | None = None
        """Status of `GET users/by-username` once a user was revoked."""
        self.next_id = 100
        self.lock = threading.Lock()

    def handle(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            path = request.url.path.removeprefix("/api/")
            body = json.loads(request.content) if request.content else {}
            self.calls.append((request.method, path, body))
            crash = self._crash_point(request.method, path)
            if crash == "before":
                raise Crash()
            response = self._route(request.method, path, body)
            if crash == "after":
                raise Crash()
            return response

    def _crash_point(self, method: str, path: str) -> str | None:
        if self.crash and self.crash[0] == method and re.fullmatch(self.crash[1], path):
            point, self.crash = self.crash[2], None
            return point
        return None

    def _route(self, method: str, path: str, body: dict) -> httpx.Response:
        parts = path.split("/")
        if method == "GET" and parts[:2] == ["users", "by-username"]:
            if self.by_name_after_revoke and self.count("POST", r"users/\d+/actions/revoke"):
                return httpx.Response(self.by_name_after_revoke, json={"message": "denied"})
            found = next((u for u in self.users.values() if u["username"] == parts[2]), None)
            return _ok(found) if found else httpx.Response(404)
        if method == "GET" and parts[0] == "users":
            found = self.users.get(int(parts[1]))
            return _ok(found) if found else httpx.Response(404)
        if method == "POST" and path == "users":
            if self.create_failures:
                self.create_failures -= 1
                return httpx.Response(503, json={"message": "example outage"})
            response = self._create(body)
            if self.garble_create and response.status_code == 200:
                return httpx.Response(200, json={"response": {"id": "garbled"}})
            return response
        if method == "POST" and path.endswith("/actions/revoke"):
            user = self.users[int(parts[1])]
            user.update(_keys(), subRevokedAt=_now())
            return _ok(user)
        if method == "DELETE" and parts[0] == "users":
            if self.users.pop(int(parts[1]), None) is None:
                return httpx.Response(404)
            self.devices.pop(int(parts[1]), None)
            return _ok({"isDeleted": True})
        if method == "GET" and parts[:2] == ["hwid", "devices"]:
            listed = self.devices.get(int(parts[2]), [])
            return httpx.Response(200, json={"response": {"devices": listed, "total": len(listed)}})
        if method == "POST" and path == "hwid/devices":
            user_id = body["userId"]
            self.devices.setdefault(user_id, []).append(_device(user_id, body["hwid"]))
            listed = self.devices[user_id]
            return httpx.Response(200, json={"response": {"devices": listed, "total": len(listed)}})
        return httpx.Response(404)

    def _create(self, body: dict) -> httpx.Response:
        if any(u["username"] == body["username"] for u in self.users.values()):
            return httpx.Response(
                400,
                json={
                    "path": "/api/users",
                    "errorCode": "A019",
                    "message": "User username already exists",
                    "timestamp": _now(),
                },
            )
        taken = {u[key] for u in self.users.values() for key in ("shortUuid", "vlessUuid")}
        if self.reject_create or {body.get("shortUuid"), body.get("vlessUuid")} & taken:
            return httpx.Response(400, json={"message": "example validation error"})
        user_id, self.next_id = self.next_id, self.next_id + 1
        user = {
            "id": user_id,
            "status": "ACTIVE",
            "trafficLimitBytes": 0,
            "trafficLimitStrategy": "NO_RESET",
            "hwidDeviceLimit": 0,
            "externalSquadUuid": None,
            "telegramId": None,
            "email": None,
            "description": None,
            "tag": None,
            **_keys(),
            **{
                k: v
                for k, v in body.items()
                if k != "activeInternalSquads" and k not in self.ignore_keys
            },
            "activeInternalSquads": [
                {"uuid": s, "name": "Example"} for s in body.get("activeInternalSquads", [])
            ],
        }
        user["subscriptionUrl"] = f"https://{SUBSCRIPTIONS}/{user['shortUuid']}"
        self.users[user_id] = user
        return _ok(user)

    def add_old_user(self, username: str, telegram_id: int) -> dict:
        response = self._create(
            {
                "username": username,
                "expireAt": "2030-01-01T00:00:00.000Z",
                "hwidDeviceLimit": 2,
                "activeInternalSquads": [SQUAD],
                "telegramId": telegram_id,
            }
        )
        user = response.json()["response"]
        self.devices[user["id"]] = [_device(user["id"], f"example-hwid-{user['id']}")]
        return user

    def count(self, method: str, pattern: str) -> int:
        return sum(1 for m, p, _ in self.calls if m == method and re.fullmatch(pattern, p))


def _keys() -> dict:
    short = secrets.token_hex(12)
    return {
        "shortUuid": short,
        "subscriptionUrl": f"https://{SUBSCRIPTIONS}/{short}",
        "vlessUuid": str(uuid4()),
        "trojanPassword": secrets.token_hex(8),
        "ssPassword": secrets.token_hex(8),
    }


def _device(user_id: int, hwid: str) -> dict:
    return {
        "hwid": hwid,
        "userId": user_id,
        "platform": "Android",
        "osVersion": "14",
        "deviceModel": "Example Phone",
        "userAgent": "ExampleClient/1.0",
        "createdAt": _now(),
        "updatedAt": _now(),
    }


def _ok(value: dict) -> httpx.Response:
    return httpx.Response(200, json={"response": value})


def _now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


# A standalone installation with users named the old way


class Install:
    def __init__(self, url, panel: RenamePanel):
        self.db = Database(url)
        self.panel = panel
        self.clock = ManualClock()
        self.subs: dict[str, dict] = {}
        Configuration(self.db).update(
            {
                "remnawave_base_url": PANEL,
                "remnawave_api_token": "example-panel-token",
                "telegram_bot_username": "example_vpn_bot",
            }
        )
        with self.db.transaction() as session:
            self.code = bot_code_in(session)

    def rename(self, env=ENABLED) -> PanelRename:
        ctx = StandaloneContext(
            db=self.db,
            scope=ShopScope(
                shop_id=INSTANCE, bot_id="shop", bot_code=self.code, tg_bot_id=7_100_000_001
            ),
            clock=self.clock,
            env=env,
            panel_transport=httpx.MockTransport(self.panel.handle),
        )
        return PanelRename(ctx)

    def add(self, number: int) -> str:
        telegram_id = 100_000_100 + number
        old = f"shop__example_{number}_{telegram_id}_1"
        user = self.panel.add_old_user(old, telegram_id)
        sid = str(uuid4())
        binding = {
            "scope_id": INSTANCE,
            "generation": 1,
            "origin_nonce": uuid4().hex,
            "user_id": str(user["id"]),
            "uuid": None,
            "username": old,
            "short_uuid": user["shortUuid"],
        }
        with self.db.transaction() as session:
            account = Account(telegram_id=telegram_id, telegram_username=f"example_{number}")
            session.add(account)
            session.flush()
            session.add(
                Subscription(
                    id=sid,
                    account_id=account.id,
                    status="active",
                    expires_at=datetime(2030, 1, 1, tzinfo=UTC),
                    devices_limit=2,
                    panel_user_id=user["id"],
                    short_uuid=user["shortUuid"],
                    connection_url=user["subscriptionUrl"],
                    environment="live",
                )
            )
            session.add(
                Setting(
                    key=production_binding_key(sid),
                    value={
                        "scope_id": INSTANCE,
                        "generation": 1,
                        "origin": "new_project_identity",
                        "subscription_id": sid,
                        "account_id": str(account.id),
                        "environment": "live",
                        "binding": binding,
                        "connection_url": user["subscriptionUrl"],
                    },
                )
            )
            # Stored copies of the binding, like entitlement markers and applied jobs keep.
            session.add(Setting(key="example-marker:" + sid, value={"binding": binding}))
            session.add(
                Job(
                    key="provision:example-" + sid,
                    kind="provision",
                    account_id=account.id,
                    payload={"subscription_id": sid, "applied_binding": binding},
                    state="done",
                )
            )
        self.subs[sid] = {"telegram_id": telegram_id, "old": old, "user": dict(user)}
        return sid

    def row(self, sid: str) -> Subscription:
        with self.db.transaction() as session:
            sub = session.get(Subscription, sid)
            session.expunge(sub)
            return sub

    def setting(self, key: str) -> dict:
        with self.db.transaction() as session:
            return session.get(Setting, key).value

    def jobs(self) -> dict[str, str]:
        with self.db.transaction() as session:
            return {
                job.payload["subscription_id"]: job.state
                for job in session.scalars(select(Job).where(Job.kind == RENAME_KIND))
            }

    def start(self, env=ENABLED) -> int:
        service = self.rename(env)
        return service.start(service.preview().plan, True, "example-owner")

    def close(self) -> None:
        self.db.engine.dispose()


@pytest.fixture
def install(standalone_database):  # noqa: F811
    shop = Install(standalone_database, RenamePanel())
    try:
        yield shop
    finally:
        shop.close()


def assert_moved(shop: Install, sid: str) -> None:
    """The subscription is on a spec 5.4 user with the old link, keys and devices."""
    before = shop.subs[sid]
    old = before["user"]
    name = f"{shop.code}_tg_{before['telegram_id']}"
    (user,) = [u for u in shop.panel.users.values() if u["username"] == name]
    for field in ("shortUuid", "vlessUuid", "trojanPassword", "ssPassword", "expireAt"):
        assert user[field] == old[field], field
    assert user["tag"] == shop.code.upper()
    assert user["description"] == "бот @example_vpn_bot"
    assert user["telegramId"] == before["telegram_id"]
    assert user["hwidDeviceLimit"] == 2
    assert [s["uuid"] for s in user["activeInternalSquads"]] == [SQUAD]
    assert old["id"] not in shop.panel.users, "the old user is deleted"
    assert [d["hwid"] for d in shop.panel.devices[user["id"]]] == [f"example-hwid-{old['id']}"]
    sub = shop.row(sid)
    assert sub.panel_user_id == user["id"] and sub.rw_username == name
    assert sub.short_uuid == old["shortUuid"]
    assert sub.connection_url == old["subscriptionUrl"]
    assert sub.rw_rename_step == "done"
    assert sub.rw_old_user_id == old["id"] and sub.rw_old_username == before["old"]
    assert sub.rw_old_short_uuid is sub.rw_old_trojan_password is sub.rw_old_devices is None
    binding = shop.setting(production_binding_key(sid))["binding"]
    assert binding["username"] == name and binding["user_id"] == str(user["id"])
    assert binding["short_uuid"] == old["shortUuid"]
    assert shop.setting("example-marker:" + sid)["binding"] == binding
    with shop.db.transaction() as session:
        job = session.scalar(select(Job).where(Job.key == "provision:example-" + sid))
        assert job.payload["applied_binding"] == binding


# Migration on the fca70ae copy


def _stored(engine) -> str:
    with engine.connect() as connection:
        value = connection.scalar(
            text("SELECT value::text FROM v5_settings WHERE key = :key"), {"key": BOT_CODE_KEY}
        )
    return json.loads(json.loads(value)["value"])


def test_shop_0027_on_the_fca70ae_copy(restored):  # noqa: F811
    upgrade(restored)
    upgraded = state(restored)
    assert_preserved(upgraded)  # old names in `panel_production:*` and every row kept
    code = _stored(restored)
    assert re.fullmatch(r"[b-df-hj-np-tv-xz0-9]{6}", code)
    upgrade(restored)
    assert _stored(restored) == code and state(restored) == upgraded

    # Running the generation again (a repeated migration) keeps the stored ID.
    spec = importlib.util.spec_from_file_location("panel_names_0027", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with restored.begin() as connection:
        module._bot_code(connection)
    assert _stored(restored) == code

    with restored.connect() as connection:
        assert (
            connection.scalar(
                text("SELECT count(*) FROM v5_accounts WHERE rw_name_base IS NOT NULL")
            )
            == 0
        )
        assert (
            connection.scalar(
                text("SELECT count(*) FROM v5_subscriptions WHERE rw_username IS NOT NULL")
            )
            == 0
        )
        names = connection.execute(
            text("SELECT value::text FROM v5_settings WHERE key LIKE 'panel_production:%'")
        ).scalars()
        assert all(json.loads(value)["binding"]["username"].startswith("shop__") for value in names)

    db = Database(restored.url)
    try:
        service = rename_service(db, "dd17817a-10b7-470f-bdc2-0e1c7de5c380", env={})
        before = state(restored)
        preview = service.preview()
        assert state(restored) == before, "the dry run writes nothing"
        assert preview.bot_code == code and not preview.enabled
        assert preview.total == 4
        for item in preview.items:
            assert item.old_name.startswith("shop__example_")
            telegram_id = item.old_name.rsplit("_", 2)[1]
            assert item.new_name == f"{code}_tg_{telegram_id}"
            assert follows_rule(item.new_name, code)
        with pytest.raises(DomainError) as refused:
            service.start(preview.plan, True, "example-owner")
        assert refused.value.code == "panel_rename_unconfirmed"
        assert RENAME_ENV in refused.value.message
        assert state(restored) == before
    finally:
        db.engine.dispose()


def test_shop_0027_replaces_an_unreadable_bot_id(restored):  # noqa: F811
    with restored.begin() as connection:
        connection.execute(
            text("INSERT INTO v5_settings (key, value) VALUES (:key, CAST(:value AS json))"),
            {"key": BOT_CODE_SETTING, "value": json.dumps({"value": '"BAD"'})},
        )
    upgrade(restored)
    assert re.fullmatch(r"[b-df-hj-np-tv-xz0-9]{6}", _stored(restored))


# New users by the 1.5 rule


async def test_a_new_panel_user_gets_the_spec_name_tag_and_contacts(standalone_harness):  # noqa: F811,E501
    h = standalone_harness
    s, shop, panel, commerce = await _production_shop(h)
    commerce.public_settings.telegram_bot_username = "example_vpn_bot"
    c = await customer(h, s)
    trial = await h.backends(s).subscriptions.start_trial(s, c.id, key(s))
    commerce.provisioning.run_jobs()
    sub, jobs = _row(shop, trial.id)
    assert jobs["provision"][0] == "done", jobs
    with shop.db.transaction() as session:
        code = bot_code_in(session)
        account = session.get(Account, sub.account_id)
        base = account.rw_name_base
        telegram_id = account.telegram_id
    (user,) = panel.users.values()
    name = f"{code}_tg_{telegram_id}"
    assert user["username"] == name == base == sub.rw_username
    assert user["tag"] == code.upper()
    assert user["telegramId"] == telegram_id
    assert user["description"] == "бот @example_vpn_bot"
    with shop.db.transaction() as session:
        record = session.get(Setting, production_binding_key(trial.id)).value
    assert record["binding"]["username"] == name and record["naming"]["version"] == 2
    service = rename_service(shop.db, s.shop_id, env={})
    assert service.preview().total == 0, "a spec 5.4 name is never renamed"


# Rename


def test_dry_run_and_the_start_guards(install):
    sids = [install.add(n) for n in range(3)]
    service = install.rename(env={})
    preview = service.preview()
    assert preview.total == 3 and not preview.enabled
    assert {item.subscription_id for item in preview.items} == set(sids)
    assert all(item.new_name.startswith(install.code + "_tg_") for item in preview.items)
    with pytest.raises(DomainError, match=RENAME_ENV):
        service.start(preview.plan, True, "example-owner")
    enabled = install.rename()
    with pytest.raises(DomainError, match="Отметьте"):
        enabled.start(preview.plan, False, "example-owner")
    with pytest.raises(DomainError, match="Список изменился"):
        enabled.start("0" * 32, True, "example-owner")
    assert install.jobs() == {} and install.panel.count("POST", "users") == 0
    assert all(install.row(sid).rw_username is None for sid in sids), "nothing reserved"
    assert enabled.start(preview.plan, True, "example-owner") == 3
    assert install.start() == 0, "a second start queues nothing new"


def test_happy_path_and_idempotency(install):
    sids = [install.add(n) for n in range(3)]
    assert install.start() == 3
    assert install.rename().run_due() == 3
    for sid in sids:
        assert_moved(install, sid)
    assert set(install.jobs().values()) == {"done"}
    calls = len(install.panel.calls)
    assert install.rename().run_due() == 0
    assert install.rename().preview().total == 0
    assert install.start() == 0
    assert len(install.panel.calls) == calls, "a repeat makes no panel calls"


CRASHES = [
    ("GET", r"users/\d+", "before"),
    ("POST", r"users/\d+/actions/revoke", "after"),
    ("POST", "users", "before"),
    ("POST", "users", "after"),
    ("POST", "hwid/devices", "after"),
    ("DELETE", r"users/\d+", "after"),
]


@pytest.mark.parametrize("crash", CRASHES, ids=lambda c: f"{c[0]}-{c[1]}-{c[2]}")
def test_a_crash_at_any_panel_call_resumes(install, crash):
    sid = install.add(1)
    assert install.start() == 1
    install.panel.crash = crash
    with pytest.raises(Crash):
        install.rename().run_due()
    assert install.jobs() == {sid: "running"}
    # The lease keeps another worker away until it runs out.
    assert install.rename().run_due() == 0
    install.clock.advance(timedelta(minutes=11))
    # Without the env confirmation a started move is still finished.
    env = {} if install.row(sid).rw_rename_step in ("saved", "revoked", "created") else ENABLED
    assert install.rename(env).run_due() == 1
    assert_moved(install, sid)
    assert install.panel.count("POST", r"users/\d+/actions/revoke") == 1
    # A delete repeated after a crash meets 404, which counts as done (spec 5.7).
    assert install.panel.count("DELETE", r"users/\d+") == (2 if crash[0] == "DELETE" else 1)


def test_panel_refusal_rolls_back_to_the_old_user(install):
    sid = install.add(1)
    old = install.subs[sid]["user"]
    install.start()
    install.panel.reject_create = True
    assert install.rename().run_due() == 0
    assert install.jobs() == {sid: "failed"}
    sub = install.row(sid)
    revoked = dict(install.panel.users[old["id"]])
    assert revoked["username"] == old["username"], "the old user and its name stay"
    assert revoked["shortUuid"] != old["shortUuid"]
    assert sub.rw_rename_step == "failed" and sub.rw_username is None
    assert sub.panel_user_id == old["id"]
    assert sub.short_uuid == revoked["shortUuid"]
    assert sub.connection_url == revoked["subscriptionUrl"]
    binding = install.setting(production_binding_key(sid))["binding"]
    assert binding["short_uuid"] == revoked["shortUuid"] and binding["username"] == old["username"]
    assert install.setting("example-marker:" + sid)["binding"] == binding
    assert len(install.panel.users) == 1, "no second user left behind"
    with install.db.transaction() as session:
        record = stored_record(session, "job", rename_record_id(sid))
    assert record is not None and record.hint == LINK_CHANGED_HINT and not record.resolved

    # The owner fixes the panel and starts again: the move goes through from the new link.
    install.panel.reject_create = False
    assert install.start() == 1
    assert install.rename().run_due() == 1
    sub = install.row(sid)
    user = install.panel.users[sub.panel_user_id]
    assert user["username"] == f"{install.code}_tg_{install.subs[sid]['telegram_id']}"
    assert user["shortUuid"] == revoked["shortUuid"]
    with install.db.transaction() as session:
        assert stored_record(session, "job", rename_record_id(sid)).resolved


def test_a_foreign_user_with_the_new_name_stops_before_any_change(install):
    sid = install.add(1)
    old = install.subs[sid]["user"]
    name = f"{install.code}_tg_{install.subs[sid]['telegram_id']}"
    foreign = install.panel.add_old_user(name, 999_000_001)
    install.start()
    assert install.rename().run_due() == 0
    assert install.jobs() == {sid: "failed"}
    assert install.panel.count("POST", r"users/\d+/actions/revoke") == 0
    assert install.panel.users[foreign["id"]]["shortUuid"] == foreign["shortUuid"]
    assert install.panel.users[old["id"]]["shortUuid"] == old["shortUuid"]
    sub = install.row(sid)
    assert sub.rw_rename_step == "planned" and sub.short_uuid == old["shortUuid"]
    with install.db.transaction() as session:
        record = stored_record(session, "job", rename_record_id(sid))
    assert "чужим" in record.hint and "ссылка прежняя" in record.hint


def assert_rolled_back(install: Install, sid: str) -> None:
    """The move failed for good, the client is on the old user's new working link."""
    old = install.subs[sid]["user"]
    current = install.panel.users[old["id"]]
    assert current["shortUuid"] != old["shortUuid"]
    assert install.jobs() == {sid: "failed"}
    sub = install.row(sid)
    assert sub.rw_rename_step == "failed" and sub.rw_username is None
    assert sub.panel_user_id == old["id"] and sub.short_uuid == current["shortUuid"]
    assert sub.connection_url == current["subscriptionUrl"]
    name = f"{install.code}_tg_{install.subs[sid]['telegram_id']}"
    assert not [u for u in install.panel.users.values() if u["username"] == name]


def test_a_refused_lookup_after_revoke_rolls_back(install):
    sid = install.add(1)
    install.start()
    install.panel.by_name_after_revoke = 403
    assert install.rename().run_due() == 0
    assert_rolled_back(install, sid)


def test_a_long_outage_after_revoke_never_ends_half_done(install):
    from shop_bot.standalone.panel import STUCK_HINT

    sid = install.add(1)
    install.start()
    install.panel.create_failures = 13
    tokens = set()
    for _ in range(13):
        assert install.rename().run_due() == 0
        assert install.jobs() == {sid: "scheduled"}
        assert install.row(sid).rw_rename_step == "revoked"
        with install.db.transaction() as session:
            job = session.scalar(select(Job).where(Job.kind == RENAME_KIND))
            delay = job.available_at - install.clock.now()
            record = stored_record(session, "job", rename_record_id(sid))
        assert timedelta(0) < delay <= timedelta(minutes=5), "the client may have no VPN"
        # The alert is there after the first failure and is not written again on repeats.
        assert record is not None and record.hint == STUCK_HINT and record.state == "pending"
        tokens.add(record.token)
        install.clock.advance(delay)
    assert len(tokens) == 1
    assert install.rename().run_due() == 1
    assert_moved(install, sid)
    with install.db.transaction() as session:
        assert stored_record(session, "job", rename_record_id(sid)).resolved


def test_an_unreadable_answer_to_a_made_user_is_resolved_by_name(install):
    sid = install.add(1)
    install.start()
    install.panel.garble_create = True
    assert install.rename().run_due() == 1
    assert_moved(install, sid)
    assert install.panel.count("POST", "users") == 1


def test_an_unreadable_answer_with_another_link_removes_that_user(install):
    sid = install.add(1)
    install.start()
    install.panel.garble_create = True
    install.panel.ignore_keys = ("shortUuid",)
    assert install.rename().run_due() == 0
    assert_rolled_back(install, sid)


def test_a_made_user_is_known_even_if_the_rejection_mark_fails(install, monkeypatch):
    from sqlalchemy.exc import OperationalError

    sid = install.add(1)
    install.start()
    install.panel.ignore_keys = ("vlessUuid",)  # the panel drops the old keys
    original, calls = PanelRename._mark_rejected, []

    def flaky(self, *args):
        calls.append(args)
        if len(calls) == 1:
            raise OperationalError("example", {}, Exception("connection lost"))
        return original(self, *args)

    monkeypatch.setattr(PanelRename, "_mark_rejected", flaky)
    assert install.rename().run_due() == 0
    assert install.jobs() == {sid: "scheduled"}
    made = [u for u in install.panel.users.values() if u["username"].startswith(install.code)]
    assert len(made) == 1
    assert install.row(sid).rw_rename["created_id"] == made[0]["id"]
    install.clock.advance(timedelta(hours=2))
    assert install.rename().run_due() == 0
    assert_rolled_back(install, sid)
    assert install.panel.count("POST", "users") == 1


def test_two_runners_move_each_user_once(install):
    sids = [install.add(n) for n in range(6)]
    install.start()
    barrier = threading.Barrier(2)

    def run(_):
        service = install.rename()
        barrier.wait(timeout=10)
        return service.run_due(limit=100)

    with ThreadPoolExecutor(2) as pool:
        finished = sum(pool.map(run, range(2)))
    install.clock.advance(timedelta(minutes=2))
    finished += install.rename().run_due(limit=100)  # anything a busy lock pushed back
    assert finished == 6
    for sid in sids:
        assert_moved(install, sid)
    assert install.panel.count("POST", "users") == 6
    assert install.panel.count("POST", r"users/\d+/actions/revoke") == 6


def test_the_web_page_shows_the_dry_run_and_guards_the_start(install, app, monkeypatch):  # noqa: F811
    from types import SimpleNamespace

    from shop_bot.port.context import install as install_runtime

    sid = install.add(1)
    client = app.test_client()
    login(client)  # the login of the legacy store, before the runtime is in place
    from shop_bot.db.settings import get_setting

    Configuration(install.db).update(
        {key: get_setting(key) or "" for key in ("panel_login", "panel_password_hash")}
    )
    install_runtime(
        SimpleNamespace(
            db=install.db, instance_id=INSTANCE, configuration=Configuration(install.db)
        )
    )
    try:
        monkeypatch.delenv(RENAME_ENV, raising=False)
        page = client.get("/panel-rename").text
        assert install.code in page and install.subs[sid]["old"] in page
        assert f"{install.code}_tg_{install.subs[sid]['telegram_id']}" in page
        assert RENAME_ENV in page and 'name="confirm"' not in page
        csrf = token(client, "/panel-rename")
        plan = install.rename().preview().plan
        refused = client.post("/panel-rename", data={"csrf_token": csrf, "plan": plan})
        assert refused.status_code == 302 and install.jobs() == {}
        monkeypatch.setenv(RENAME_ENV, "true")
        page = client.get("/panel-rename").text
        assert 'name="confirm"' in page
        client.post("/panel-rename", data={"csrf_token": csrf, "plan": plan})
        assert install.jobs() == {}, "no confirmation, no start"
        client.post("/panel-rename", data={"csrf_token": csrf, "plan": plan, "confirm": "yes"})
        assert install.jobs() == {sid: "scheduled"}
    finally:
        install_runtime(None)
