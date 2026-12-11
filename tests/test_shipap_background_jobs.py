"""Background jobs that never ran in production (ported from shipap f5d6a2a).

Upstream runs these against PostgreSQL, a fake Remnawave panel and full checkout fixtures.
Here the real Commerce, PanelContactSync, SubscriptionEngagement and RetentionService run on
SQLite: the PostgreSQL lock functions are no-op stand-ins, SQLite datetimes are read back as
UTC, and the production scope proofs (registered binding, owned panel user) are stand-ins.
"""

import asyncio
import hashlib
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from vless_shopbot_infrastructure import panel_entitlements
from vless_shopbot_infrastructure.commerce import Commerce
from vless_shopbot_infrastructure.db import (
    Account,
    Audit,
    Base,
    Database,
    Job,
    Notification,
    Setting,
    Subscription,
    now,
)
from vless_shopbot_infrastructure.panel import PanelMissing, PanelReview
from vless_shopbot_infrastructure.panel_contacts import (
    PanelContactSync,
    contact_key,
    profile_contacts,
)
from vless_shopbot_infrastructure.retention import RetentionService
from vless_shopbot_infrastructure.subscription_engagement import SubscriptionEngagement

ACCOUNT, TELEGRAM, SID = 7, 4567, "sub-expired"
BINDING = {
    "user_id": "41",
    "origin_nonce": "a" * 32,
    "short_uuid": "short-uuid-0000000041",
    "username": "shop_41",
}


def _as_utc(target, *_):
    for attribute in target.__mapper__.column_attrs:
        value = target.__dict__.get(attribute.key)
        if isinstance(value, datetime) and value.tzinfo is None:
            target.__dict__[attribute.key] = value.replace(tzinfo=UTC)


@pytest.fixture
def jobs(tmp_path):
    db = Database("sqlite:///" + str(tmp_path / "jobs.db"))

    @event.listens_for(db.engine, "connect")
    def postgres_functions(connection, _):
        connection.create_function("pg_advisory_xact_lock", 1, lambda key: None)
        connection.create_function("pg_try_advisory_lock", 1, lambda key: 1)
        connection.create_function("pg_advisory_unlock", 1, lambda key: 1)
        connection.create_function("hashtextextended", 2, lambda value, seed: 0)
        # Used by the operations snapshot's delivery-review digest.
        connection.create_function("convert_to", 2, lambda value, encoding: value.encode())
        connection.create_function("sha256", 1, lambda value: hashlib.sha256(value).digest())
        connection.create_function("encode", 2, lambda value, kind: value.hex())

    event.listen(Base, "load", _as_utc, propagate=True)
    event.listen(Base, "refresh", _as_utc, propagate=True)
    Base.metadata.create_all(db.engine)
    with db.transaction() as session:
        session.add(Account(id=ACCOUNT, telegram_id=TELEGRAM))
        session.add(
            Subscription(
                id=SID,
                account_id=ACCOUNT,
                status="expired",
                expires_at=now() - timedelta(days=8),
                devices_limit=1,
                panel_user_id=41,
                short_uuid=BINDING["short_uuid"],
            )
        )
    config = SimpleNamespace(
        test_telegram_recipients=str(TELEGRAM),
        email_allowlist=[],
        admin_telegram_allowlist=(),
        owner_id=None,
        current_admin_ids=lambda: (),
    )
    try:
        yield SimpleNamespace(db=db, config=config)
    finally:
        event.remove(Base, "load", _as_utc)
        event.remove(Base, "refresh", _as_utc)
        db.engine.dispose()


def add_job(db, key, kind, account=ACCOUNT, **values):
    with db.transaction() as session:
        job = Job(key=key, kind=kind, account_id=account, **values)
        session.add(job)
        session.flush()
        return job.id


def job_by_key(db, key):
    with db.transaction() as session:
        job = session.scalar(select(Job).where(Job.key == key))
        return SimpleNamespace(
            state=job.state,
            attempts=job.attempts,
            last_error=job.last_error,
            available_at=job.available_at,
            payload=job.payload,
        )


class ContactPanel:
    """Stand-in for RemnawaveProduction.sync_contacts: records calls, optionally fails."""

    contract = "3.4_id"
    api_host = "panel.example"

    def __init__(self, failure=None):
        self.calls, self.failure = [], failure

    def sync_contacts(self, binding, contacts, *, before_patch, before_start=None):
        self.calls.append((binding["user_id"], contacts))
        if self.failure:
            raise self.failure
        before_patch()
        return {}


def contact_sync(jobs, monkeypatch, panel, *, scope_valid=True):
    policy = SimpleNamespace(
        production=True,
        scoped_payments=False,
        scope=SimpleNamespace(scope_id="shop"),
        require_current=lambda session, capability=None: None,
    )

    def rows(self, session, jid, sid, owner, *, gate=True):
        # Stand-in for the production proof (registered binding, owner, marker generation).
        if not scope_valid:
            raise PanelReview("panel_contact_scope_changed")
        return session.get(Account, owner), session.get(Subscription, sid), session.get(Job, jid)

    monkeypatch.setattr(PanelContactSync, "_rows", rows)
    return PanelContactSync(
        SimpleNamespace(db=jobs.db, panel_provider=panel, runtime_policy=policy)
    )


def add_contact_job(db, sid=SID, account=ACCOUNT, **values):
    with db.transaction() as session:
        goal = profile_contacts(session.get(Account, account))
    payload = {
        "version": 1,
        "scope_id": "shop",
        "environment": "live",
        "subscription_id": sid,
        "account_id": str(account),
        "binding": BINDING,
        "goal_generation": 1,
        "goal": goal,
        "source_event": "provisioned:job",
        "attempt": None,
    }
    return add_job(db, contact_key(sid), "panel_contact", account, payload=payload, **values)


# Generic dispatcher (upstream test_panel_route_sync.py)


def test_generic_dispatcher_leaves_dedicated_contact_and_engagement_jobs(jobs):
    # Regression: the generic fallback deferred these as provider_unavailable before their
    # dedicated runners saw them, so they never finished and blocked expiry cleanup.
    due = now() - timedelta(seconds=1)
    for kind in ("panel_contact", "subscription_engagement"):
        add_job(
            jobs.db,
            "synthetic-dedicated:" + kind,
            kind,
            payload={"subscription_id": SID},
            available_at=due,
        )
    Commerce(jobs.db, local_test=True).run_jobs(limit=50)
    for kind in ("panel_contact", "subscription_engagement"):
        job = job_by_key(jobs.db, "synthetic-dedicated:" + kind)
        assert (job.state, job.attempts, job.last_error) == ("pending", 0, None)
        assert job.available_at == due


# Contact sync (upstream test_panel_contact_sync.py)


def test_missing_panel_user_stops_for_review_instead_of_retry_loop(jobs, monkeypatch):
    panel = ContactPanel(PanelMissing("panel_user_missing"))
    service = contact_sync(jobs, monkeypatch, panel)
    add_contact_job(jobs.db)
    assert service.run_pending() == 0
    job = job_by_key(jobs.db, contact_key(SID))
    assert (job.state, job.last_error) == ("review", "panel_user_missing")
    with jobs.db.transaction() as session:
        session.scalar(select(Job).where(Job.key == contact_key(SID))).available_at = now()
    assert service.run_pending() == 0
    assert len(panel.calls) == 1


@pytest.mark.parametrize("panel_class", ["RemnawaveV3", "RemnawaveProduction"])
def test_contact_sync_reports_a_missing_panel_user_before_any_patch(panel_class):
    from vless_shopbot_infrastructure import panel_v3

    requests = []
    panel = SimpleNamespace(
        validate_binding=lambda binding: None,
        _request=lambda method, path, *args, **kwargs: requests.append(method),  # GET 404: None
        _identity=lambda current, binding: None,
        _connection=lambda current, binding: None,
        scoped_runtime_policy=SimpleNamespace(require=lambda capability: None),
    )
    with pytest.raises(PanelMissing, match="panel_user_missing"):
        getattr(panel_v3, panel_class).sync_contacts(
            panel, BINDING, {"telegramId": TELEGRAM}, before_patch=lambda: None
        )
    assert requests == ["GET"]


def test_unavailable_panel_still_retries_contact_sync(jobs, monkeypatch):
    # Regression guard: only a missing user stops; other panel failures keep the 30 s retry.
    from vless_shopbot_infrastructure.panel import PanelUnavailable

    service = contact_sync(jobs, monkeypatch, ContactPanel(PanelUnavailable("panel_unavailable")))
    add_contact_job(jobs.db)
    assert service.run_pending() == 0
    job = job_by_key(jobs.db, contact_key(SID))
    assert (job.state, job.last_error) == ("pending", "panel_contact_unavailable")
    assert job.available_at > now()


@pytest.mark.parametrize(
    "archive,expected",
    [
        ("verified", ("canceled", "panel_contact_subscription_archived")),
        ("none", ("review", "panel_contact_scope_changed")),
        ("unverifiable", ("review", "panel_contact_scope_changed")),
    ],
)
def test_verified_archive_closes_contact_job_instead_of_review(
    jobs, monkeypatch, archive, expected
):
    # "verified" fails on old code; "none" and "unverifiable" are regression guards.
    from vless_shopbot_core.errors import DomainError
    from vless_shopbot_infrastructure import subscription_archive
    from vless_shopbot_infrastructure.provisioning import Provisioning

    panel = ContactPanel()
    service = contact_sync(jobs, monkeypatch, panel, scope_valid=False)
    add_contact_job(jobs.db)
    monkeypatch.setattr(
        Provisioning,
        "_production_rows",
        lambda self, session, jid, sid, owner, **_: (
            session.get(Account, owner),
            session.get(Subscription, sid),
            session.get(Job, jid),
        ),
    )

    def archive_state(session, sub):
        if archive == "unverifiable":
            raise DomainError(
                "subscription_archive_invalid", "Архив подписки требует проверки.", 409
            )
        return object() if archive == "verified" and sub.id == SID else None

    monkeypatch.setattr(subscription_archive, "state_in", archive_state)
    assert service.run_pending() == 0 and panel.calls == []
    job = job_by_key(jobs.db, contact_key(SID))
    assert (job.state, job.last_error) == expected


# Archive closes contact sync (upstream test_subscription_archive_events.py)


def archive_now(jobs, monkeypatch):
    from vless_shopbot_infrastructure.panel_events import PanelEvents
    from vless_shopbot_infrastructure.subscription_archive import archive_absence_in

    proof = {"contract": "3.4_id", "panel_host": "panel.example"}
    monkeypatch.setattr(PanelEvents, "_owned", lambda self, session, sub: (BINDING, proof))
    cleanup = add_job(
        jobs.db,
        "subscription-cleanup:" + SID,
        "subscription_cleanup",
        state="done",
        attempts=1,
        payload={"phase": "archived", "attempted_at": now().isoformat()},
    )
    commerce = SimpleNamespace(
        db=jobs.db,
        panel_provider=SimpleNamespace(contract="3.4_id"),
        public_settings=jobs.config,
        accounts=None,
    )
    with jobs.db.transaction() as session:
        sub = session.get(Subscription, SID)
        archive_absence_in(
            session, commerce, sub, BINDING, reason="expiry_cleanup", proof_id=cleanup
        )
    with jobs.db.transaction() as session:
        audit = session.scalar(select(Audit).where(Audit.action == "subscription_archive"))
        return audit.details


@pytest.mark.parametrize("contact_state", ["pending", "in_flight", "review"])
def test_archive_closes_open_contact_job_without_panel_call(jobs, monkeypatch, contact_state):
    add_job(
        jobs.db,
        contact_key(SID),
        "panel_contact",
        state=contact_state,
        attempts=3,
        payload={"subscription_id": SID, "goal": {"telegramId": None}},
    )
    details = archive_now(jobs, monkeypatch)
    job = job_by_key(jobs.db, contact_key(SID))
    assert (job.state, job.last_error, job.attempts) == (
        "canceled",
        "panel_contact_subscription_archived",
        3,
    )
    assert job.payload == {"subscription_id": SID, "goal": {"telegramId": None}}
    assert details["contact_job_closed"] is True


def test_archive_leaves_finished_contact_job_unchanged(jobs, monkeypatch):
    add_job(jobs.db, contact_key(SID), "panel_contact", state="done", payload={})
    details = archive_now(jobs, monkeypatch)
    assert job_by_key(jobs.db, contact_key(SID)).state == "done"
    assert details["contact_job_closed"] is False


# Retention end to end: the symptom


def test_expired_subscription_is_scheduled_for_panel_deletion_after_backlog_jobs_run(
    jobs, monkeypatch
):
    """Only engagement and contact jobs held the account: retention used to stop at job_unresolved."""
    # The generic loop already deferred both many times before this fix.
    deferred = {
        "state": "pending",
        "attempts": 9,
        "last_error": "provider_unavailable",
        "available_at": now() - timedelta(seconds=1),
    }
    add_job(
        jobs.db,
        "engagement-check:" + SID + ":" + BINDING["origin_nonce"],
        "subscription_engagement",
        payload={
            "subscription_id": SID,
            "owner_id": str(ACCOUNT),
            "origin_nonce": BINDING["origin_nonce"],
            "user_id": BINDING["user_id"],
        },
        **deferred,
    )
    add_contact_job(jobs.db, **deferred)
    with jobs.db.transaction() as session:
        session.add(Setting(key="subscription_retention", value={"enabled": True}))
        session.add(
            Setting(
                key="engagement:" + SID,
                value={"created_at": (now() - timedelta(days=38)).isoformat()},
            )
        )
    panel = ContactPanel()
    engagement_reads = []
    commerce = Commerce(jobs.db, local_test=True)
    commerce.panel_provider = SimpleNamespace(
        contract="3.4_id",
        api_host="panel.example",
        engagement_snapshot=lambda binding: engagement_reads.append(binding) or {},
    )
    retention = RetentionService(commerce, jobs.config)
    monkeypatch.setattr(RetentionService, "_owned", lambda self, session, sub: (BINDING, {}))
    expiry = now() - timedelta(days=8)
    monkeypatch.setattr(
        panel_entitlements, "verified_service_horizon", lambda session, sub, moment: expiry
    )
    with jobs.db.transaction() as session:
        held = retention.decision_in(session, session.get(Subscription, SID), now()).reason
    assert held == "job_unresolved"

    # One application pass of the background groups that own these jobs.
    Commerce(jobs.db, local_test=True).run_jobs()
    contact_sync(jobs, monkeypatch, panel).run_pending()
    SubscriptionEngagement(commerce, SimpleNamespace(emit_in=None)).run_due()

    assert job_by_key(jobs.db, contact_key(SID)).state == "done"
    assert engagement_reads == []
    with jobs.db.transaction() as session:
        assert session.scalar(select(Notification.id)) is None
        decision = retention.decision_in(session, session.get(Subscription, SID), now())
    assert (decision.eligible, decision.reason) == (True, "due")
    assert retention.schedule_due() == 1
    with jobs.db.transaction() as session:
        cleanup = session.scalar(select(Job).where(Job.kind == "subscription_cleanup"))
        assert cleanup.account_id == ACCOUNT and cleanup.state == "pending"


# Runtime.work wiring


def test_runtime_work_runs_the_three_dedicated_handlers_with_error_isolation(monkeypatch, caplog):
    import shop_bot.port.runtime as runtime_module
    from shop_bot.port.lifecycle import Lifecycle
    from shop_bot.port.runtime import Runtime
    from vless_shopbot_infrastructure import (
        broadcasts,
        panel_contacts,
        scheduler,
        subscription_archive,
        subscription_engagement,
    )

    calls, built = Counter(), Counter()

    def recorder(name, failure=None):
        def run(*args, **kwargs):
            calls[name] += 1
            if failure:
                raise failure
            return 0

        return run

    class Contacts:
        def __init__(self, commerce):
            assert commerce is rt.commerce
            self.run_pending = recorder("contacts")

    class Engagement:
        def __init__(self, commerce, notifications):
            assert (commerce, notifications) == (rt.commerce, rt.notifications)
            self.run_due = recorder("engagement", RuntimeError("panel"))

    class ArchiveNotices:
        def __init__(self, commerce, notifications):
            assert (commerce, notifications) == (rt.commerce, rt.notifications)
            built["archive"] += 1
            self.run_pending = recorder("archive")

    class Quiet:
        def __init__(self, *args):
            pass

        def __getattr__(self, name):
            return recorder("other")

    monkeypatch.setattr(panel_contacts, "PanelContactSync", Contacts)
    monkeypatch.setattr(subscription_engagement, "SubscriptionEngagement", Engagement)
    monkeypatch.setattr(subscription_archive, "DeferredArchiveOwnerNotices", ArchiveNotices)
    monkeypatch.setattr(scheduler, "Scheduler", Quiet)
    monkeypatch.setattr(broadcasts, "BroadcastService", Quiet)

    rt = Runtime.__new__(Runtime)
    rt.lock, rt.settings = Lifecycle(), None
    rt.commerce = SimpleNamespace(
        run_jobs=recorder("run_jobs"),
        retention=SimpleNamespace(schedule_due=recorder("other"), run_jobs=recorder("other")),
    )
    rt.payments = SimpleNamespace(recover=recorder("other"))
    rt.events = SimpleNamespace(reconcile_pending=recorder("other"))
    rt.notifications = SimpleNamespace(deliver_pending=recorder("other"))
    rt.refresh_mappings = recorder("other")

    class Stop(Exception):
        pass

    real_sleep, slept = asyncio.sleep, Counter()

    async def sleep(interval):
        slept[interval] += 1
        if slept[60] >= 2 and slept[300] >= 1:
            raise Stop
        await real_sleep(0.01)

    monkeypatch.setattr(
        runtime_module,
        "asyncio",
        SimpleNamespace(sleep=sleep, create_task=asyncio.create_task, gather=asyncio.gather),
    )
    with caplog.at_level(logging.ERROR), pytest.raises(Stop):
        asyncio.run(rt.work())
    assert calls["contacts"] >= 1 and calls["run_jobs"] >= 1
    # The failing engagement pass does not skip the owner-notice replay after it.
    assert calls["engagement"] >= 2 and calls["archive"] >= 2
    assert built["archive"] == 1  # one replay keeps its cursor across passes
    assert "task=events error_type=RuntimeError" in caplog.text


# Contact sync retries are bounded and never hold the head of the queue


def test_repeated_panel_review_stops_for_review_after_growing_delays(jobs, monkeypatch):
    panel = ContactPanel(PanelReview("panel_contact_invalid"))
    service = contact_sync(jobs, monkeypatch, panel)
    add_contact_job(jobs.db)
    delays = []
    for _ in range(5):
        with jobs.db.transaction() as session:
            session.scalar(select(Job).where(Job.key == contact_key(SID))).available_at = now()
        before = now()
        assert service.run_pending() == 0
        job = job_by_key(jobs.db, contact_key(SID))
        if job.state == "pending":
            delays.append(round((job.available_at - before).total_seconds() / 30))
    assert delays == [1, 2, 4, 8]
    assert (job.state, job.last_error, job.attempts) == ("review", "panel_contact_review", 5)
    assert len(panel.calls) == 5


def test_unverifiable_contact_jobs_do_not_starve_a_fresh_one(jobs, monkeypatch):
    from vless_shopbot_infrastructure.provisioning import Provisioning

    panel = ContactPanel()
    service = contact_sync(jobs, monkeypatch, panel)
    proven = PanelContactSync._rows

    def rows(self, session, jid, sid, owner, *, gate=True):
        if sid.startswith("broken-"):
            raise PanelReview("panel_contact_scope_changed")
        return proven(self, session, jid, sid, owner, gate=gate)

    def production_rows(self, session, jid, sid, owner, **_):
        raise PanelReview("panel_owner_changed")

    monkeypatch.setattr(PanelContactSync, "_rows", rows)
    monkeypatch.setattr(Provisioning, "_production_rows", production_rows)
    with jobs.db.transaction() as session:
        for index in range(60):
            session.add(Account(id=1000 + index, telegram_id=20_000 + index))
            session.flush()
            session.add(Subscription(id=f"broken-{index:02}", account_id=1000 + index))
    for index in range(60):
        add_contact_job(
            jobs.db,
            sid=f"broken-{index:02}",
            account=1000 + index,
            attempts=7,
            available_at=now() - timedelta(days=2),
        )
    add_contact_job(jobs.db)
    passes = 0
    while job_by_key(jobs.db, contact_key(SID)).state != "done" and passes < 5:
        service.run_pending()
        passes += 1
    # 60 unverifiable jobs, 20 per pass: the fresh job runs in the pass right after them.
    assert passes == 4 and len(panel.calls) == 1
    with jobs.db.transaction() as session:
        broken = list(session.scalars(select(Job).where(Job.key != contact_key(SID))))
    assert {job.state for job in broken} == {"pending"}
    assert {job.attempts for job in broken} == {8}
    assert min(job.available_at for job in broken) > now()


# Operations attention (upstream operational_monitor.py)


def test_contact_job_in_review_is_an_operations_signal(jobs):
    from vless_shopbot_infrastructure.operational_monitor import OperationalMonitor

    add_contact_job(jobs.db, state="review", last_error="panel_user_missing")
    snapshot = OperationalMonitor(jobs.db, jobs.config).snapshot()
    assert snapshot["counts"]["job"] == 1
    [item] = [row for row in snapshot["items"] if row["kind"] == "job"]
    assert item["state"] == "review"
