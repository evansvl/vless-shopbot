"""Panel deletion «через N дней после окончания»: the policy days instead of a fixed 7.

SQLite as in test_shipap_background_jobs.py: the real RetentionService (schedule_due, run_jobs,
archive) runs; the scope proof, the verified expiry horizon and the panel are stand-ins.
Tests marked «Regression guard» also pass on early builds and pin behavior that must not change.
"""

import logging
from datetime import timedelta
from types import SimpleNamespace

import pytest
import test_shipap_background_jobs as background
import test_shipap_renewal_reminders_scheduler as reminder_tests
from pydantic import ValidationError
from sqlalchemy import select
from test_shipap_background_jobs import BINDING, SID

from sunrise_infrastructure import panel_entitlements
from sunrise_infrastructure.commerce import Commerce
from sunrise_infrastructure.db import (
    Account,
    Audit,
    Job,
    Notification,
    Setting,
    StaffRole,
    Subscription,
    now,
)
from sunrise_infrastructure.panel_events import PanelEvents
from sunrise_infrastructure.panel_v3 import instant
from sunrise_infrastructure.retention import (
    RetentionPolicy,
    RetentionService,
    RetentionState,
    fenced_in,
    state_in,
)

jobs = background.jobs  # the shared SQLite fixture
reminders = reminder_tests.reminders  # the shared reminder fixture
OWNER = 99


# Policy


@pytest.mark.parametrize(
    "value",
    [
        {"enabled": True, "days_after_expiry": 7},
        {"enabled": False, "days_after_expiry": 7},
        {"enabled": True},
        {},
    ],
)
def test_regression_guard_rows_saved_by_3_0_1_still_validate(value):
    # Regression guard: every row the old code could write stays valid and means 7 days.
    policy = RetentionPolicy.model_validate(value)
    assert policy.days_after_expiry == 7
    assert policy.enabled is value.get("enabled", False)


@pytest.mark.parametrize("days", [0, 1, 3, 30, 365])
def test_days_from_0_to_365_are_accepted(days):
    policy = RetentionPolicy.model_validate({"enabled": True, "days_after_expiry": days})
    assert policy.days_after_expiry == days
    assert policy.deletes is (days > 0)
    assert (
        RetentionPolicy.model_validate({"enabled": False, "days_after_expiry": days}).deletes
        is False
    )


@pytest.mark.parametrize(
    "value",
    [
        {"enabled": True, "days_after_expiry": -1},
        {"enabled": True, "days_after_expiry": 366},
        {"enabled": True, "days_after_expiry": "7"},
        {"enabled": True, "days_after_expiry": True},
        {"enabled": "true", "days_after_expiry": 7},
        {"enabled": True, "days_after_expiry": 7, "extra": 1},
    ],
)
def test_regression_guard_invalid_policy_is_rejected(value):
    # Regression guard: strict and closed, as before.
    with pytest.raises(ValidationError):
        RetentionPolicy.model_validate(value)


def test_fractional_days_are_rejected():
    # Early builds compared with Literal[7] and let 7.0 through; days are now a strict integer.
    with pytest.raises(ValidationError):
        RetentionPolicy.model_validate({"enabled": True, "days_after_expiry": 7.0})
    assert RetentionPolicy.model_validate(
        {"enabled": True, "days_after_expiry": 8}
    ).delay == timedelta(days=8)


def test_owner_saves_days_with_a_clear_error_for_invalid_input():
    from sunrise_core.errors import DomainError
    from sunrise_infrastructure.admin import Admin

    saved = []
    admin = SimpleNamespace(_save_setting=lambda *args: saved.append(args) or args[2])
    assert Admin.save_retention(admin, "actor", True, 30, "reason") == {
        "enabled": True,
        "days_after_expiry": 30,
    }
    assert saved == [
        ("actor", "subscription_retention", {"enabled": True, "days_after_expiry": 30}, "reason")
    ]
    for days in (-1, 366, "30"):
        with pytest.raises(DomainError) as error:
            Admin.save_retention(admin, "actor", True, days, "reason")
        assert (
            error.value.message
            == "Укажите целое число дней от 0 до 365. 0 выключает удаление из панели."
        )
        assert "—" not in error.value.message
    assert len(saved) == 1


# Scheduling and deletion


class CleanupPanel:
    """Stand-in for the scoped cleanup GET and DELETE of one owned panel user."""

    contract = "3.4_id"
    api_host = "panel.example"

    def __init__(self, expiry):
        self.expiry, self.deleted, self.reads, self.deletes = expiry, False, 0, 0

    def cleanup_snapshot(self, binding):
        self.reads += 1
        return (
            None if self.deleted else {"status": "EXPIRED", "expires_at": self.expiry.isoformat()}
        )

    def delete_user(self, binding, *, before_delete):
        before_delete()
        self.deletes += 1
        self.deleted = True


def set_policy(db, value):
    with db.transaction() as session:
        row = session.get(Setting, "subscription_retention")
        if row is None:
            session.add(Setting(key="subscription_retention", value=value))
        else:
            row.value = value


def retention(jobs, monkeypatch, expired_ago, policy):
    """Real RetentionService over the fixture subscription that expired ``expired_ago`` ago."""
    expiry = now() - expired_ago
    with jobs.db.transaction() as session:
        session.get(Subscription, SID).expires_at = expiry
        session.add(Account(id=OWNER, telegram_id=1234))
        session.flush()
        session.add(StaffRole(account_id=OWNER, role="owner"))
    set_policy(jobs.db, policy)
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
    return SimpleNamespace(
        service=RetentionService(commerce, jobs.config), panel=panel, expiry=expiry
    )


def stored_state(db):
    with db.transaction() as session:
        row = session.get(Setting, "retention:" + SID)
        return dict(row.value) if row else None


def notifications(db):
    with db.transaction() as session:
        return [(item.kind, item.body) for item in session.scalars(select(Notification))]


def cleanup_jobs(db):
    with db.transaction() as session:
        return [
            (job.state, job.attempts)
            for job in session.scalars(select(Job).where(Job.kind == "subscription_cleanup"))
        ]


@pytest.mark.parametrize("days, unit", [(3, "3 дня"), (10, "10 дней")])
def test_deletion_waits_the_policy_days_and_the_owner_notice_names_them(
    jobs, monkeypatch, caplog, days, unit
):
    early = retention(
        jobs,
        monkeypatch,
        timedelta(days=days) - timedelta(hours=1),
        {"enabled": True, "days_after_expiry": days},
    )
    assert early.service.schedule_due() == 0
    assert cleanup_jobs(jobs.db) == []

    expiry = now() - timedelta(days=days, hours=1)
    with jobs.db.transaction() as session:
        session.get(Subscription, SID).expires_at = expiry
    monkeypatch.setattr(
        panel_entitlements, "verified_service_horizon", lambda session, sub, moment: expiry
    )
    early.panel.expiry = expiry
    assert early.service.schedule_due() == 1
    state = stored_state(jobs.db)
    assert state["days_after_expiry"] == days
    assert instant(state["deadline"]) == instant(state["expires_at"]) + timedelta(days=days)

    with caplog.at_level(logging.INFO, logger="sunrise_infrastructure.retention"):
        assert early.service.run_jobs() == 1
    assert early.panel.deletes == 1
    assert stored_state(jobs.db)["phase"] == "archived"
    sent = dict(notifications(jobs.db))
    assert sorted(sent) == ["subscription_deleted", "subscription_deleted_owner"]
    assert f"Причина: {unit} после окончания" in sent["subscription_deleted_owner"]
    assert "—" not in sent["subscription_deleted_owner"]


@pytest.mark.parametrize(
    "value",
    [{"enabled": True, "days_after_expiry": 0}, {"enabled": False, "days_after_expiry": 0}],
)
def test_zero_days_never_schedules_a_deletion(jobs, monkeypatch, value):
    context = retention(jobs, monkeypatch, timedelta(days=400), value)
    assert context.service.schedule_due() == 0
    assert cleanup_jobs(jobs.db) == [] and stored_state(jobs.db) is None
    with jobs.db.transaction() as session:
        decision = context.service.decision_in(session, session.get(Subscription, SID), now())
        projection = context.service.projection_in(session, session.get(Subscription, SID))
    assert (decision.eligible, decision.reason) == (False, "disabled")
    assert projection["cleanup_at"] is None and projection["cleanup_days"] is None


def scheduled(jobs, monkeypatch):
    # Within 24 hours of the deadline: on time, so the deletion sends its notices.
    context = retention(
        jobs, monkeypatch, timedelta(days=7, hours=1), {"enabled": True, "days_after_expiry": 7}
    )
    assert context.service.schedule_due() == 1
    assert stored_state(jobs.db)["phase"] == "pending"
    return context


def assert_closed_without_deletion(jobs, context, code):
    assert context.service.run_jobs() == 0
    assert context.panel.reads == 0 and context.panel.deletes == 0  # no panel call at all
    assert cleanup_jobs(jobs.db) == [("done", 0)]
    state = stored_state(jobs.db)
    assert state["phase"] == "canceled" and state["attempted_at"] is None
    assert notifications(jobs.db) == []
    with jobs.db.transaction() as session:
        sub = session.get(Subscription, SID)
        assert state_in(session, sub).phase == "canceled"
        assert fenced_in(session, sub) is False  # renewal and payments are open again
        codes = [
            audit.details["code"]
            for audit in session.scalars(
                select(Audit).where(Audit.action == "subscription_retention")
            )
        ]
    assert codes[-1] == code


def test_switching_to_zero_days_cancels_a_scheduled_deletion_without_messages(jobs, monkeypatch):
    context = scheduled(jobs, monkeypatch)
    set_policy(jobs.db, {"enabled": True, "days_after_expiry": 0})
    assert_closed_without_deletion(jobs, context, "disabled_before_attempt")
    assert context.service.schedule_due() == 0


def test_regression_guard_disabling_cancels_a_scheduled_deletion_without_messages(
    jobs, monkeypatch
):
    # Regression guard: enabled=false already cancelled an unattempted deletion in early builds.
    context = scheduled(jobs, monkeypatch)
    set_policy(jobs.db, {"enabled": False, "days_after_expiry": 7})
    assert_closed_without_deletion(jobs, context, "disabled_before_attempt")


def test_longer_period_after_scheduling_defers_instead_of_deleting(jobs, monkeypatch):
    context = scheduled(jobs, monkeypatch)
    set_policy(jobs.db, {"enabled": True, "days_after_expiry": 30})
    assert_closed_without_deletion(jobs, context, "deferred_by_policy_days")
    # Not due under 30 days: nothing is queued again yet.
    assert context.service.schedule_due() == 0
    assert cleanup_jobs(jobs.db) == [("done", 0)]
    # Back to a period that is already over: a fresh deletion is scheduled and runs.
    set_policy(jobs.db, {"enabled": True, "days_after_expiry": 5})
    assert context.service.schedule_due() == 1
    assert stored_state(jobs.db)["days_after_expiry"] == 5
    assert context.service.run_jobs() == 1 and context.panel.deletes == 1


def test_shorter_period_after_scheduling_deletes_and_reports_the_effective_days(jobs, monkeypatch):
    from sunrise_infrastructure.subscription_archive import ArchiveState, owner_deletion_intent_in

    context = scheduled(jobs, monkeypatch)
    set_policy(jobs.db, {"enabled": True, "days_after_expiry": 2})
    with jobs.db.transaction() as session:
        projection = context.service.projection_in(session, session.get(Subscription, SID))
    assert projection["cleanup_days"] == 2
    assert instant(projection["cleanup_at"]) == context.expiry + timedelta(days=2)

    assert context.service.run_jobs() == 1
    assert context.panel.deletes == 1
    state = stored_state(jobs.db)
    assert state["phase"] == "archived" and state["days_after_expiry"] == 2
    assert instant(state["deadline"]) == context.expiry + timedelta(days=2)
    # The effective deadline is 5 days past: an overdue deletion, so no notices were sent.
    assert notifications(jobs.db) == []
    with jobs.db.transaction() as session:
        assert state_in(session, session.get(Subscription, SID)).days_after_expiry == 2
        projection = context.service.projection_in(session, session.get(Subscription, SID))
        archive = ArchiveState.model_validate(session.get(Setting, "archive:" + SID).value)
        bodies = []
        service = SimpleNamespace(
            emit_in=lambda *args, **kwargs: bodies.append(args[5]) or SimpleNamespace(id="n1")
        )
        owner_deletion_intent_in(
            session,
            service,
            SimpleNamespace(id=OWNER),
            archive.model_copy(update={"owner_intent_id": None}),
        )
    assert projection["cleanup_days"] == 2
    (body,) = bodies
    assert "Причина: 2 дня после окончания" in body


def test_state_scheduled_by_3_0_1_without_days_still_validates_and_deletes(jobs, monkeypatch):
    context = scheduled(jobs, monkeypatch)
    with jobs.db.transaction() as session:
        row = session.get(Setting, "retention:" + SID)
        legacy = dict(row.value)
        assert legacy.pop("days_after_expiry") == 7
        row.value = legacy
        job = session.get(Job, legacy["job_id"])
        job.payload = dict(legacy)
    assert RetentionState.model_validate(legacy).days_after_expiry == 7
    with jobs.db.transaction() as session:
        state = state_in(session, session.get(Subscription, SID))
        assert state.phase == "pending" and state.days_after_expiry == 7
    assert context.service.run_jobs() == 1
    assert context.panel.deletes == 1 and stored_state(jobs.db)["phase"] == "archived"
    sent = dict(notifications(jobs.db))
    assert "Причина: 7 дней после окончания" in sent["subscription_deleted_owner"]


def test_state_deadline_must_match_the_days_it_remembers(jobs, monkeypatch):
    from sunrise_core.errors import DomainError

    scheduled(jobs, monkeypatch)

    def store(days, deadline_days):
        with jobs.db.transaction() as session:
            row = session.get(Setting, "retention:" + SID)
            deadline = instant(row.value["expires_at"]) + timedelta(days=deadline_days)
            value = dict(row.value, days_after_expiry=days, deadline=deadline.isoformat())
            row.value = value
            session.get(Job, value["job_id"]).payload = dict(value)

    store(5, 5)
    with jobs.db.transaction() as session:
        assert state_in(session, session.get(Subscription, SID)).days_after_expiry == 5
    store(6, 5)
    with jobs.db.transaction() as session:
        with pytest.raises(DomainError):
            state_in(session, session.get(Subscription, SID))


# Texts


@pytest.mark.parametrize(
    "count, text",
    [
        (1, "1 день"),
        (2, "2 дня"),
        (4, "4 дня"),
        (5, "5 дней"),
        (11, "11 дней"),
        (12, "12 дней"),
        (21, "21 день"),
        (22, "22 дня"),
        (111, "111 дней"),
        (365, "365 дней"),
    ],
)
def test_day_count_plural(count, text):
    from sunrise_core.plural import day_count

    assert day_count(count) == text


def test_regression_guard_remaining_days_text_is_unchanged():
    # Regression guard: dates.remaining_days now uses the shared plural helper.
    from sunrise_bot.dates import remaining_days

    moment = now()
    assert remaining_days(moment + timedelta(days=1, hours=1), instant=moment) == "остался 1 день"
    assert remaining_days(moment + timedelta(days=3, hours=1), instant=moment) == "осталось 3 дня"
    assert (
        remaining_days(moment + timedelta(days=11, hours=1), instant=moment) == "осталось 11 дней"
    )
    assert remaining_days(moment + timedelta(days=21, hours=1), instant=moment) == "остался 21 день"


@pytest.mark.parametrize("days, unit", [(1, "1 день"), (3, "3 дня"), (30, "30 дней")])
def test_bot_notice_names_the_policy_days(days, unit):
    from sunrise_bot import copy

    notice = copy.retention_notice(
        {"retention_state": "none", "cleanup_at": now().isoformat(), "cleanup_days": days}
    )
    assert notice.startswith(
        f"Удаление VPN-подписки из панели запланировано через {unit} после окончания срока"
    )
    assert "—" not in notice


def test_regression_guard_bot_notice_omits_deletion_when_off():
    # Regression guard: without a planned deletion the notice has no deletion sentence.
    from sunrise_bot import copy

    assert copy.retention_notice({"retention_state": "none", "cleanup_at": None}) == ""


def test_projection_carries_the_policy_days(jobs, monkeypatch):
    context = retention(
        jobs, monkeypatch, timedelta(days=1), {"enabled": True, "days_after_expiry": 3}
    )
    with jobs.db.transaction() as session:
        projection = context.service.projection_in(session, session.get(Subscription, SID))
    assert projection["cleanup_days"] == 3
    assert instant(projection["cleanup_at"]) == context.expiry + timedelta(days=3)
    set_policy(jobs.db, {"enabled": False, "days_after_expiry": 3})
    with jobs.db.transaction() as session:
        projection = context.service.projection_in(session, session.get(Subscription, SID))
    assert projection["cleanup_at"] is None and projection["cleanup_days"] is None


def test_owner_deletion_message_names_the_days_without_dashes():
    from sunrise_infrastructure.subscription_archive import ArchiveState, owner_deletion_message

    state = ArchiveState(
        subscription_id=SID,
        owner_id="7",
        environment="local_test",
        contract="3.4_id",
        panel_host="panel.example",
        binding=BINDING,
        subscription_version=1,
        reason="expiry_cleanup",
        proof_id="job",
        deleted_at=now().isoformat(),
        tariff_name="Тариф",
        subscription_name="Моя подписка",
        remaining_seconds=-60,
        device_limit=1,
    )
    message = owner_deletion_message(state, 21)
    assert "Причина: 21 день после окончания" in message
    assert "—" not in message


# The expiry reminder (real Scheduler from test_shipap_renewal_reminders_scheduler.py)


@pytest.mark.parametrize(
    "value, sentence",
    [
        (
            {"enabled": True, "days_after_expiry": 3},
            "Через 3 дня после окончания срока VPN-подписка будет удалена из панели.",
        ),
        (
            {"enabled": True, "days_after_expiry": 21},
            "Через 21 день после окончания срока VPN-подписка будет удалена из панели.",
        ),
        ({"enabled": True, "days_after_expiry": 0}, None),
        pytest.param(
            {"enabled": False, "days_after_expiry": 7}, None, id="regression-guard-disabled"
        ),
    ],
)
def test_expiry_reminder_names_the_policy_days_or_omits_deletion(
    reminders, monkeypatch, value, sentence
):
    monkeypatch.setattr(RetentionService, "_owned", lambda self, session, sub: (BINDING, {}))
    monkeypatch.setattr(RetentionService, "_holds", lambda self, *args, **kwargs: None)
    with reminders.db.transaction() as session:
        session.add(Setting(key="subscription_retention", value=value))
    reminder_tests.subscription(reminders, 1, now() - timedelta(hours=2))
    assert reminder_tests.scheduler(reminders).remind() == 1
    (notice,) = reminder_tests.expiry_notices(reminders.db)
    if sentence:
        assert sentence in notice.body
    else:
        assert "удалена из панели" not in notice.body
    assert "—" not in notice.body
