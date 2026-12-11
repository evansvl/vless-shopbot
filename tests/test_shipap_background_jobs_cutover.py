"""Safe cutover for background handlers that never ran in production (not in upstream).

Engagement checks and deferred owner archive notices queued long ago must complete without an
outdated message; contact sync may catch up silently within its per-pass limit. SQLite as in
test_shipap_background_jobs.py; panel reads and the archive scope proof are stand-ins.
"""

import logging
from datetime import timedelta
from types import SimpleNamespace

import pytest
import test_shipap_background_jobs as background
from sqlalchemy import select
from test_shipap_background_jobs import (
    ACCOUNT,
    BINDING,
    SID,
    ContactPanel,
    add_contact_job,
    add_job,
    contact_sync,
    job_by_key,
)

from vless_shopbot_infrastructure import subscription_archive
from vless_shopbot_infrastructure.commerce import Commerce
from vless_shopbot_infrastructure.db import Account, Job, Notification, Setting, Subscription, now
from vless_shopbot_infrastructure.panel_contacts import contact_key
from vless_shopbot_infrastructure.subscription_engagement import SubscriptionEngagement

jobs = background.jobs  # the shared SQLite fixture

ENGAGEMENT_KEY = "engagement-check:" + SID + ":" + BINDING["origin_nonce"]
PAYLOAD = {
    "subscription_id": SID,
    "owner_id": str(ACCOUNT),
    "origin_nonce": BINDING["origin_nonce"],
    "user_id": BINDING["user_id"],
}


def engagement_service(jobs, monkeypatch):
    """Real run_due; the scope proof, panel read and observation are recorded stand-ins."""
    from vless_shopbot_infrastructure import subscription_engagement
    from vless_shopbot_infrastructure.panel_events import PanelEvents

    reads, observed = [], []
    commerce = SimpleNamespace(
        db=jobs.db,
        panel_provider=SimpleNamespace(
            engagement_snapshot=lambda binding: reads.append(binding) or {}
        ),
        public_settings=jobs.config,
    )
    state = SimpleNamespace(
        created_at=None,
        origin_nonce=BINDING["origin_nonce"],
        user_id=BINDING["user_id"],
        ever_connected_at=None,
    )

    def state_in(session, sub):
        if sub.id.startswith("broken-"):
            raise ValueError("engagement_scope_invalid")
        row = session.get(Setting, "engagement:" + sub.id)
        state.created_at = row.value["created_at"] if row else None
        return state

    monkeypatch.setattr(subscription_engagement, "state_in", state_in)
    monkeypatch.setattr(PanelEvents, "_owned", lambda self, session, sub: (BINDING, {}))
    monkeypatch.setattr(
        subscription_engagement.panel_entitlements, "local_status", lambda s, sub: "active"
    )
    monkeypatch.setattr(
        subscription_engagement.panel_entitlements, "remote_status", lambda s, sub: None
    )
    monkeypatch.setattr(
        subscription_engagement.panel_entitlements, "pending_target", lambda s, sub: None
    )
    # observe_in is where the help and first-connection notices are emitted.
    monkeypatch.setattr(
        SubscriptionEngagement,
        "observe_in",
        lambda self, session, sub, snapshot: observed.append(sub.id),
    )
    return SubscriptionEngagement(commerce, SimpleNamespace(emit_in=None)), reads, observed


def queue_engagement(jobs, created_ago, **values):
    with jobs.db.transaction() as session:
        session.add(
            Setting(
                key="engagement:" + SID, value={"created_at": (now() - created_ago).isoformat()}
            )
        )
    add_job(
        jobs.db,
        ENGAGEMENT_KEY,
        "subscription_engagement",
        payload=PAYLOAD,
        available_at=values.pop("available_at", now() - created_ago + timedelta(hours=24)),
        **values,
    )


@pytest.mark.parametrize(
    "created_ago,deferred",
    [
        (timedelta(days=30), False),
        # The generic loop kept pushing available_at forward; the original due time still counts.
        (timedelta(days=30), True),
        (timedelta(hours=48, minutes=1), False),
    ],
)
def test_stale_engagement_check_completes_without_panel_read_or_message(
    jobs, monkeypatch, caplog, created_ago, deferred
):
    service, reads, observed = engagement_service(jobs, monkeypatch)
    extra = (
        {
            "attempts": 12,
            "last_error": "provider_unavailable",
            "available_at": now() - timedelta(seconds=1),
        }
        if deferred
        else {}
    )
    queue_engagement(jobs, created_ago, **extra)
    with caplog.at_level(
        logging.INFO, logger="vless_shopbot_infrastructure.subscription_engagement"
    ):
        assert service.run_due() == 0
    job = job_by_key(jobs.db, ENGAGEMENT_KEY)
    assert (job.state, job.last_error) == ("done", "engagement_check_stale")
    assert reads == [] and observed == []
    assert "operation=subscription_engagement stale_skipped=1" in caplog.text


@pytest.mark.parametrize("created_ago", [timedelta(hours=24), timedelta(hours=47)])
def test_recent_engagement_check_still_reads_panel_and_observes(
    jobs, monkeypatch, caplog, created_ago
):
    # Regression guard: the stale rule must not swallow a check due within the last 24 hours.
    service, reads, observed = engagement_service(jobs, monkeypatch)
    queue_engagement(jobs, created_ago)
    with caplog.at_level(
        logging.INFO, logger="vless_shopbot_infrastructure.subscription_engagement"
    ):
        assert service.run_due() == 1
    assert job_by_key(jobs.db, ENGAGEMENT_KEY).state == "done"
    assert reads == [BINDING] and observed == [SID]
    assert "stale_skipped" not in caplog.text


def test_failing_retried_engagement_checks_do_not_starve_a_fresh_one(jobs, monkeypatch):
    service, reads, observed = engagement_service(jobs, monkeypatch)
    with jobs.db.transaction() as session:
        for index in range(60):
            session.add(Account(id=1000 + index, telegram_id=20_000 + index))
            session.flush()
            session.add(Subscription(id=f"broken-{index:02}", account_id=1000 + index))
    for index in range(60):
        # Retried by the old generic loop and due 6 h ago: not stale, but failing.
        add_job(
            jobs.db,
            f"engagement-check:broken-{index:02}",
            "subscription_engagement",
            account=1000 + index,
            payload=PAYLOAD
            | {"subscription_id": f"broken-{index:02}", "owner_id": str(1000 + index)},
            attempts=4,
            available_at=now() - timedelta(hours=6),
        )
    queue_engagement(jobs, timedelta(hours=24, seconds=1))
    passes = 0
    while observed == [] and passes < 3:
        service.run_due()
        passes += 1
    # 60 failing checks, 50 per pass: the fresh one runs in the second pass.
    assert passes == 2 and reads == [BINDING] and observed == [SID]
    with jobs.db.transaction() as session:
        broken = list(session.scalars(select(Job).where(Job.key.like("engagement-check:broken-%"))))
    assert {job.state for job in broken} == {"done"}  # abandoned after 3+ attempts, no message
    assert all(job.attempts == 5 for job in broken)


OWNER = 99


def archive_notices(jobs, monkeypatch, deleted_ago):
    """Real DeferredArchiveOwnerNotices; the verified live archive proof is a stand-in."""
    from vless_shopbot_infrastructure.subscription_archive import (
        ArchiveState,
        DeferredArchiveOwnerNotices,
    )

    policy = SimpleNamespace(
        production=True,
        scope=SimpleNamespace(
            scope_id="shop",
            panel=SimpleNamespace(origin="https://panel.example", contract="3.4_id"),
        ),
        require_current=lambda session, capability=None: None,
    )
    state = ArchiveState(
        subscription_id=SID,
        owner_id=str(ACCOUNT),
        environment="live",
        contract="3.4_id",
        panel_host="panel.example",
        binding=BINDING | {"scope_id": "shop", "generation": 1, "uuid": None},
        subscription_version=1,
        reason="expiry_cleanup",
        proof_id="cleanup-job",
        deleted_at=(now() - deleted_ago).isoformat(),
        tariff_name="Тариф",
        subscription_name="Моя подписка",
        device_limit=1,
    )
    with jobs.db.transaction() as session:
        session.add(Account(id=OWNER, telegram_id=1234))
        session.add(Setting(key="archive:" + SID, value=state.model_dump()))

    def state_in(session, sub):
        return subscription_archive.ArchiveState.model_validate(
            session.get(Setting, "archive:" + sub.id).value
        )

    monkeypatch.setattr(subscription_archive, "state_in", state_in)
    monkeypatch.setattr(
        subscription_archive,
        "owner_account_in",
        lambda session, settings: session.get(Account, OWNER),
    )
    jobs.config.test_telegram_recipients += ",1234"
    jobs.config.owner_id, jobs.config.current_admin_ids = "1234", lambda: ("1234",)
    commerce = SimpleNamespace(db=jobs.db, runtime_policy=policy, public_settings=jobs.config)
    return DeferredArchiveOwnerNotices(commerce)


def owner_notices(jobs):
    with jobs.db.transaction() as session:
        return [
            item.kind
            for item in session.scalars(
                select(Notification).where(Notification.account_id == OWNER)
            )
        ]


def test_stale_deferred_owner_archive_notice_completes_without_message(jobs, monkeypatch, caplog):
    service = archive_notices(jobs, monkeypatch, timedelta(days=3))
    with caplog.at_level(logging.INFO, logger="vless_shopbot_infrastructure.subscription_archive"):
        assert service.run_pending() == 0
    assert owner_notices(jobs) == []
    with jobs.db.transaction() as session:
        value = session.get(Setting, "archive:" + SID).value
    assert value["owner_intent_id"] == subscription_archive.STALE_OWNER_NOTICE_ID
    assert "operation=archive_owner_notice stale_skipped=1" in caplog.text
    # Completed: the next replay no longer selects it.
    assert service.run_pending() == 0 and owner_notices(jobs) == []


def test_recent_deferred_owner_archive_notice_is_still_sent(jobs, monkeypatch):
    # Regression guard: an archive from the last 24 hours keeps its owner notice.
    service = archive_notices(jobs, monkeypatch, timedelta(hours=23))
    assert service.run_pending() == 1
    assert owner_notices(jobs) == ["subscription_deleted_owner"]
    with jobs.db.transaction() as session:
        value = session.get(Setting, "archive:" + SID).value
        notice = session.scalar(select(Notification.id).where(Notification.account_id == OWNER))
    assert value["owner_intent_id"] == notice


def test_contact_backlog_catches_up_after_generic_pass_within_per_pass_limit(jobs, monkeypatch):
    """The access group runs the generic loop first; contact jobs must survive it for their runner."""
    deferred = {
        "attempts": 5,
        "last_error": "provider_unavailable",
        "available_at": now() - timedelta(days=2),
    }
    with jobs.db.transaction() as session:
        for index in range(25):
            session.add(Account(id=100 + index, telegram_id=10_000 + index))
            session.flush()
            session.add(Subscription(id=f"sub-{index:02}", account_id=100 + index, status="active"))
    for index in range(25):
        add_contact_job(jobs.db, sid=f"sub-{index:02}", account=100 + index, **deferred)
    panel = ContactPanel()
    service = contact_sync(jobs, monkeypatch, panel)
    Commerce(jobs.db, local_test=True).run_jobs()
    assert service.run_pending() == 20  # the existing per-pass limit
    assert len(panel.calls) == 20
    Commerce(jobs.db, local_test=True).run_jobs()
    assert service.run_pending() == 5
    with jobs.db.transaction() as session:
        states = {
            job.state for job in session.scalars(select(Job).where(Job.kind == "panel_contact"))
        }
        assert states == {"done"}
        assert session.scalar(select(Notification.id)) is None
    assert job_by_key(jobs.db, contact_key("sub-00")).last_error is None


class CleanupPanel:
    """Stand-in for the scoped cleanup GET and DELETE of one owned panel user."""

    contract = "3.4_id"
    api_host = "panel.example"

    def __init__(self, expiry):
        self.expiry, self.deleted, self.deletes = expiry, False, 0

    def cleanup_snapshot(self, binding):
        return (
            None if self.deleted else {"status": "EXPIRED", "expires_at": self.expiry.isoformat()}
        )

    def delete_user(self, binding, *, before_delete):
        before_delete()
        self.deletes += 1
        self.deleted = True


def delete_expired(jobs, monkeypatch, caplog, expired_ago):
    """Real schedule_due, run_jobs and archive_absence_in; scope proof and panel are stand-ins."""
    from vless_shopbot_infrastructure import panel_entitlements
    from vless_shopbot_infrastructure.db import Audit, StaffRole
    from vless_shopbot_infrastructure.panel_events import PanelEvents
    from vless_shopbot_infrastructure.retention import RetentionService

    expiry = now() - expired_ago
    with jobs.db.transaction() as session:
        session.get(Subscription, SID).expires_at = expiry
        session.add(Setting(key="subscription_retention", value={"enabled": True}))
        session.add(Account(id=OWNER, telegram_id=1234))
        session.flush()
        session.add(StaffRole(account_id=OWNER, role="owner"))
    jobs.config.test_telegram_recipients += ",1234"
    jobs.config.owner_id, jobs.config.current_admin_ids = "1234", lambda: ("1234",)
    proof = {"contract": "3.4_id", "panel_host": "panel.example"}
    monkeypatch.setattr(PanelEvents, "_owned", lambda self, session, sub: (BINDING, proof))
    monkeypatch.setattr(RetentionService, "_owned", lambda self, session, sub: (BINDING, proof))
    monkeypatch.setattr(
        panel_entitlements, "verified_service_horizon", lambda session, sub, moment: expiry
    )
    panel = CleanupPanel(expiry)
    commerce = Commerce(jobs.db, local_test=True)
    commerce.panel_provider, commerce.public_settings = panel, jobs.config
    retention = RetentionService(commerce, jobs.config)
    assert retention.schedule_due() == 1
    with caplog.at_level(logging.INFO, logger="vless_shopbot_infrastructure.retention"):
        assert retention.run_jobs() == 1
    assert panel.deletes == 1
    with jobs.db.transaction() as session:
        state = session.get(Setting, "archive:" + SID).value
        audit = session.scalar(select(Audit).where(Audit.action == "subscription_archive"))
        kinds = sorted(item.kind for item in session.scalars(select(Notification)))
    return state, audit.details, kinds


def test_on_time_panel_deletion_keeps_user_and_owner_notices(jobs, monkeypatch, caplog):
    # Regression guard: deleted within 24 h of expiry + 7 days, messages as before.
    state, details, kinds = delete_expired(jobs, monkeypatch, caplog, timedelta(days=7, hours=1))
    assert kinds == ["subscription_deleted", "subscription_deleted_owner"]
    assert state["user_intent_id"] and state["owner_intent_id"] != "stale_skipped"
    assert details.get("overdue_silent", False) is False
    assert "overdue_silent_deletions" not in caplog.text


def test_overdue_panel_deletion_is_silent_but_archived_and_audited(jobs, monkeypatch, caplog):
    state, details, kinds = delete_expired(jobs, monkeypatch, caplog, timedelta(days=9))
    assert kinds == []
    assert state["reason"] == "expiry_cleanup" and state["user_intent_id"] is None
    assert state["owner_intent_id"] == "stale_skipped"
    assert details["source"] == "expiry_cleanup" and details["overdue_silent"] is True
    assert "operation=subscription_cleanup overdue_silent_deletions=1" in caplog.text
    # The deferred owner-notice replay does not pick it up later either.
    with jobs.db.transaction() as session:
        assert (
            session.scalar(
                select(Setting.key).where(
                    Setting.key.like("archive:%"),
                    Setting.value["owner_intent_id"].as_string().is_(None),
                )
            )
            is None
        )
