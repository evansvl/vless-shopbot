"""Renewal reminders reach inactive users (ported from shipap 00705c1, reminder part).

Upstream runs these against PostgreSQL and a fake Remnawave panel. Here the real Scheduler,
Commerce and NotificationService run on SQLite: the two PostgreSQL advisory-lock functions are
no-op stand-ins, SQLite datetimes are read back as UTC, and the panel read is the
``Commerce._refresh_panel`` call, replaced by a stand-in that records which user it read.
"""

import logging
import weakref
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select

from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.commerce import Commerce
from vless_shopbot_infrastructure.db import (
    Account,
    Agreement,
    Base,
    Database,
    Notification,
    PanelObservation,
    Product,
    Quote,
    Setting,
    Subscription,
    now,
)
from vless_shopbot_infrastructure.notifications import NotificationService
from vless_shopbot_infrastructure.scheduler import Scheduler

ACCOUNTS = {1: 456, 2: 789}


def _as_utc(target, *_):
    for attribute in target.__mapper__.column_attrs:
        value = target.__dict__.get(attribute.key)
        if isinstance(value, datetime) and value.tzinfo is None:
            target.__dict__[attribute.key] = value.replace(tzinfo=UTC)


@pytest.fixture
def reminders(tmp_path, monkeypatch):
    db = Database("sqlite:///" + str(tmp_path / "reminders.db"))

    @event.listens_for(db.engine, "connect")
    def postgres_functions(connection, _):
        connection.create_function("pg_advisory_xact_lock", 1, lambda key: None)
        connection.create_function("hashtextextended", 2, lambda value, seed: 0)

    monkeypatch.setattr("vless_shopbot_infrastructure.renewal_reminders._last_invalid", [])
    # Every test pass runs; test_remind_runs_at_most_once_a_minute checks the gate itself.
    monkeypatch.setattr(Scheduler, "REMIND_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(Scheduler, "_remind_started", weakref.WeakKeyDictionary())
    event.listen(Base, "load", _as_utc, propagate=True)
    event.listen(Base, "refresh", _as_utc, propagate=True)
    Base.metadata.create_all(db.engine)
    with db.transaction() as session:
        session.add(
            Product(
                id="plan",
                code="plan",
                name="Универсальный",
                tier_level=1,
                price=Decimal("199.00"),
                currency="RUB",
                included_devices=1,
                presentation={"periods": [{"days": 30, "months": 1, "discount_percent": "0"}]},
            )
        )
        for account, telegram_id in ACCOUNTS.items():
            session.add(Account(id=account, telegram_id=telegram_id))
    config = SimpleNamespace(
        test_telegram_recipients=",".join(str(value) for value in ACCOUNTS.values()),
        email_allowlist=[],
        admin_telegram_allowlist=(),
        owner_id=None,
        current_admin_ids=lambda: (),
    )
    commerce = Commerce(db, local_test=True, panel_provider=object())
    panel = SimpleNamespace(expiry={}, reads=[], fail=False)

    def refresh_panel(account_id, subscription_id=None):
        # Stand-in for one GET of this subscription's own panel user.
        panel.reads.append(subscription_id)
        if panel.fail:
            raise DomainError("panel_unavailable", "Панель недоступна.", 503)
        observe(db, subscription_id, panel.expiry[subscription_id])
        return {subscription_id: {"status": "ok"}}

    def renewal_offer(account_id, sid, **_):
        with db.transaction() as session:
            snapshot = {
                "action": "renew",
                "subscription_id": sid,
                "period_days": 30,
                "total": "199.00",
                "currency": "RUB",
                "selected_secondary": panel.discount.get(sid),
            }
            quote = Quote(
                account_id=account_id,
                subscription_id=sid,
                snapshot=snapshot,
                expires_at=now() + timedelta(minutes=15),
            )
            session.add(quote)
            session.flush()
            return {"id": quote.id, **snapshot}

    panel.discount = {}
    monkeypatch.setattr(commerce, "_refresh_panel", refresh_panel)
    monkeypatch.setattr(commerce, "_renewal_offer", renewal_offer)
    try:
        yield SimpleNamespace(db=db, config=config, commerce=commerce, panel=panel)
    finally:
        event.remove(Base, "load", _as_utc)
        event.remove(Base, "refresh", _as_utc)
        db.engine.dispose()


def observe(db, sid, expiry, *, observed_at=None):
    with db.transaction() as session:
        sub = session.get(Subscription, sid)
        sub.expires_at = expiry
        record = session.scalar(
            select(PanelObservation).where(PanelObservation.subscription_id == sid)
        )
        if record is None:
            record = PanelObservation(
                subscription_id=sid, kind="user", resource_id=str(sub.panel_user_id)
            )
            session.add(record)
        record.status = "ACTIVE"
        record.observed_at = observed_at or now()
        record.payload = {
            "source": "remnawave",
            "binding": {"short_uuid": sub.short_uuid, "user_id": str(sub.panel_user_id)},
            "environment": "local_test",
            "account_id": str(sub.account_id),
            "subscription_version": sub.version,
            "expires_at": expiry.isoformat(),
        }


def subscription(context, account, expiry, *, fresh=True, sid=None):
    """A panel-bound subscription; ``fresh=False`` models a user who has not opened the bot lately."""
    sid = sid or f"sub-{account}"
    with context.db.transaction() as session:
        session.add(
            Subscription(
                id=sid,
                account_id=account,
                product_id="plan",
                status="active",
                expires_at=expiry,
                panel_user_id=account,
                short_uuid=f"short-{account}",
                environment="local_test",
            )
        )
        session.add(
            Setting(
                key="panel_test:" + sid,
                value={
                    "subscription_id": sid,
                    "environment": "local_test",
                    "account_id": str(account),
                    "binding": {"short_uuid": f"short-{account}", "user_id": str(account)},
                },
            )
        )
    context.panel.expiry[sid] = expiry
    observe(context.db, sid, expiry, observed_at=None if fresh else now() - timedelta(hours=1))
    return sid


def make_stale(db, sid):
    with db.transaction() as session:
        for record in session.scalars(
            select(PanelObservation).where(PanelObservation.subscription_id == sid)
        ):
            record.observed_at = now() - timedelta(hours=1)


def expiry_notices(db, account=None):
    with db.transaction() as session:
        query = select(Notification).where(Notification.kind == "subscription_expiry")
        if account is not None:
            query = query.where(Notification.account_id == account)
        return list(session.scalars(query))


def scheduler(context):
    return Scheduler(context.commerce, context.config)


def test_fresh_reminder_has_the_price_and_dedups_without_panel_io(reminders):
    sid = subscription(reminders, 1, now() + timedelta(hours=12))
    assert scheduler(reminders).remind() == 1
    assert scheduler(reminders).remind() == 0
    assert reminders.panel.reads == []
    (notice,) = expiry_notices(reminders.db)
    action = notice.actions[0]
    assert action["operation"] == "renew" and action["metadata"]["subscription_id"] == sid
    with reminders.db.transaction() as session:
        quote = session.get(Quote, action["metadata"]["quote_id"])
        assert quote.subscription_id == sid and quote.snapshot["action"] == "renew"
    assert notice.event_key.endswith(":1d")
    assert notice.body.startswith("Тариф: Универсальный\n\nПродлите подписку до ")
    assert "Продление на 30 дней: 199,00 ₽." in notice.body
    assert "—" not in notice.title + notice.body


def test_stale_due_reminder_refreshes_only_its_own_user_once_and_is_sent(reminders):
    sid = subscription(reminders, 1, now() + timedelta(hours=12), fresh=False)
    subscription(reminders, 2, now() + timedelta(days=10), fresh=False)  # not due: never read
    assert scheduler(reminders).remind() == 1
    assert reminders.panel.reads == [sid]
    assert scheduler(reminders).remind() == 0
    make_stale(reminders.db, sid)
    assert scheduler(reminders).remind() == 0
    assert reminders.panel.reads == [sid]  # already notified for this stage: no further reads
    (notice,) = expiry_notices(reminders.db)
    assert notice.account_id == 1
    assert "Продлите подписку до" in notice.body and "чтобы не потерять доступ" in notice.body


def test_failed_refresh_sends_nothing_and_retries_at_most_every_30_minutes(reminders):
    sid = subscription(reminders, 1, now() + timedelta(hours=12), fresh=False)
    reminders.panel.fail = True
    with reminders.db.transaction() as session:
        quotes = session.scalar(select(func.count()).select_from(Quote))
    assert scheduler(reminders).remind() == 0
    assert reminders.panel.reads == [sid]
    assert scheduler(reminders).remind() == 0
    assert reminders.panel.reads == [sid]
    assert scheduler(reminders).remind(now() + timedelta(minutes=31)) == 0
    assert reminders.panel.reads == [sid, sid]
    with reminders.db.transaction() as session:
        assert session.scalar(select(func.count()).select_from(Quote)) == quotes
    assert expiry_notices(reminders.db) == []


def test_refresh_is_bounded_per_pass(reminders, monkeypatch):
    monkeypatch.setattr(Scheduler, "EXPIRY_REFRESH_BATCH", 1)
    first = subscription(reminders, 1, now() + timedelta(hours=10), fresh=False)
    second = subscription(reminders, 2, now() + timedelta(hours=12), fresh=False)
    assert scheduler(reminders).remind() == 1
    assert reminders.panel.reads == [first]
    assert scheduler(reminders).remind() == 1
    assert reminders.panel.reads == [first, second]


def test_reminder_is_sent_even_when_renewal_cannot_be_priced(reminders, monkeypatch):
    sid = subscription(reminders, 1, now() + timedelta(hours=12))

    def unpriced(*args, **kwargs):
        raise DomainError("valuation_unknown", "Нужна проверка владельцем.", 409)

    monkeypatch.setattr(reminders.commerce, "_renewal_offer", unpriced)
    assert scheduler(reminders).remind() == 1
    (notice,) = expiry_notices(reminders.db)
    assert notice.actions[0]["metadata"] == {"subscription_id": sid}
    assert "Продление на" not in notice.body and "Продлите подписку до" in notice.body


def test_one_failing_subscription_does_not_stop_the_worker_tick(reminders, monkeypatch, caplog):
    subscription(reminders, 1, now() + timedelta(hours=10))
    subscription(reminders, 2, now() + timedelta(hours=12))
    emit = NotificationService.emit_in

    def partly_broken(self, session, account, *args, **kwargs):
        if account == 1:
            raise RuntimeError("unexpected")
        return emit(self, session, account, *args, **kwargs)

    monkeypatch.setattr(NotificationService, "emit_in", partly_broken)
    with caplog.at_level(logging.WARNING, logger="vless_shopbot_infrastructure.scheduler"):
        assert scheduler(reminders).remind() == 1
    assert [notice.account_id for notice in expiry_notices(reminders.db)] == [2]
    assert any("renewal reminder skipped" in record.getMessage() for record in caplog.records)


def test_unexpected_pricing_failure_still_sends_a_priceless_reminder(
    reminders, monkeypatch, caplog
):
    sid = subscription(reminders, 1, now() + timedelta(hours=12))

    def broken(*args, **kwargs):
        raise RuntimeError("pricing bug")

    monkeypatch.setattr(reminders.commerce, "_renewal_offer", broken)
    with caplog.at_level(logging.WARNING, logger="vless_shopbot_infrastructure.scheduler"):
        assert scheduler(reminders).remind() == 1
    (notice,) = expiry_notices(reminders.db)
    assert notice.actions[0]["metadata"] == {"subscription_id": sid}
    assert "Продление на" not in notice.body
    (record,) = [r for r in caplog.records if "without a price" in r.getMessage()]
    assert "RuntimeError" in record.getMessage() and record.exc_info is None


def test_remind_runs_at_most_once_a_minute(reminders, monkeypatch):
    import time

    monkeypatch.setattr(Scheduler, "REMIND_INTERVAL_SECONDS", 60)
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    subscription(reminders, 1, now() + timedelta(hours=12))
    assert scheduler(reminders).remind() == 1
    subscription(reminders, 2, now() + timedelta(hours=12), fresh=False)
    clock[0] = 1059.0
    assert scheduler(reminders).remind() == 0  # a new Scheduler each cycle shares the gate
    assert reminders.panel.reads == []
    clock[0] = 1060.0
    assert scheduler(reminders).remind() == 1
    assert reminders.panel.reads == ["sub-2"]


@pytest.mark.parametrize("timeout,reads", [(13, 0), (11.5, 1)])
def test_panel_read_starts_only_if_its_timeout_fits_the_budget(
    reminders, timeout, reads, monkeypatch
):
    import time

    import httpx

    # A frozen clock: on a loaded runner the queries before the read could eat the 0.5 s margin.
    monkeypatch.setattr(time, "monotonic", lambda: 1000.0)
    reminders.commerce.panel_provider = SimpleNamespace(
        client=SimpleNamespace(timeout=httpx.Timeout(timeout))
    )
    subscription(reminders, 1, now() + timedelta(hours=12), fresh=False)
    assert scheduler(reminders).remind() == reads
    assert len(reminders.panel.reads) == reads


def deliver(context):
    sent = []
    service = NotificationService(
        context.db, context.config, telegram_transport=lambda *args: sent.append(args)
    )
    return service.deliver_pending(), sent


def delivery_states(db):
    from vless_shopbot_infrastructure.db import NotificationDelivery

    with db.transaction() as session:
        return [
            (row.state, row.last_error) for row in session.scalars(select(NotificationDelivery))
        ]


def test_delayed_delivery_with_stale_but_unchanged_panel_data_is_still_sent(reminders):
    sid = subscription(reminders, 1, now() + timedelta(hours=12), fresh=False)
    assert scheduler(reminders).remind() == 1
    make_stale(reminders.db, sid)  # the queue was busy for more than the 10-minute freshness window
    delivered, sent = deliver(reminders)
    assert delivered == 1 and len(sent) == 1
    assert delivery_states(reminders.db) == [("delivered", None)]


def test_delayed_delivery_is_cancelled_when_the_known_expiry_changed(reminders):
    sid = subscription(reminders, 1, now() + timedelta(hours=12))
    assert scheduler(reminders).remind() == 1
    observe(reminders.db, sid, now() + timedelta(days=30), observed_at=now() - timedelta(hours=1))
    delivered, sent = deliver(reminders)
    assert delivered == 0 and sent == []
    assert delivery_states(reminders.db) == [("cancelled", "subscription_expiry_changed")]


def add_notice(db, account, key):
    with db.transaction() as session:
        session.add(
            Notification(
                account_id=account,
                event_key=key,
                kind="subscription_expiry",
                title="Старое",
                body="Старое",
            )
        )


def test_underscore_in_a_subscription_id_is_not_a_wildcard(reminders):
    expiry = now() + timedelta(hours=12)
    sid = subscription(reminders, 1, expiry, fresh=False, sid="sub_1")
    # Same account, same stage and expiry, but another subscription id that LIKE "sub_1" would match.
    add_notice(reminders.db, 1, f"expiry:subX1:{expiry.isoformat()}:1d")
    assert scheduler(reminders).remind() == 1
    assert reminders.panel.reads == [sid]


def test_previous_term_reminder_of_the_same_stage_does_not_hide_the_new_term(reminders):
    sid = subscription(reminders, 1, now() + timedelta(hours=12), fresh=False)
    # Sent recently, inside the 96-hour lookback, for the term that has since been renewed.
    add_notice(reminders.db, 1, f"expiry:{sid}:{(now() + timedelta(hours=2)).isoformat()}:1d")
    assert scheduler(reminders).remind() == 1
    assert reminders.panel.reads == [sid]
    assert len(expiry_notices(reminders.db)) == 2


def test_next_term_gets_its_own_reminders_after_a_renewal(reminders):
    sid = subscription(reminders, 1, now() + timedelta(hours=12))
    assert scheduler(reminders).remind() == 1
    # The term moves (a renewal); the same stage for the new expiry is a new reminder.
    observe(reminders.db, sid, now() + timedelta(hours=11))
    assert scheduler(reminders).remind() == 1
    assert len({notice.event_key for notice in expiry_notices(reminders.db)}) == 2
    # An old reminder of the same stage from a previous term does not silence a stale candidate.
    with reminders.db.transaction() as session:
        for row in session.scalars(select(Notification)):
            row.created_at = now() - timedelta(days=20)
    reminders.panel.expiry[sid] = now() + timedelta(hours=10)
    observe(reminders.db, sid, reminders.panel.expiry[sid])
    make_stale(reminders.db, sid)
    assert scheduler(reminders).remind() == 1
    assert reminders.panel.reads == [sid]
    assert len({notice.event_key for notice in expiry_notices(reminders.db)}) == 3


def test_active_automatic_renewal_gets_no_manual_reminder(reminders):
    sid = subscription(reminders, 1, now() + timedelta(hours=12))
    with reminders.db.transaction() as session:
        session.add(
            Agreement(
                account_id=1,
                subscription_id=sid,
                state="active",
                consent_amount=Decimal("199"),
                currency="RUB",
            )
        )
    assert scheduler(reminders).remind() == 0
    assert expiry_notices(reminders.db) == []


def test_applied_near_expiry_discount_is_named_in_the_text(reminders):
    sid = subscription(reminders, 1, now() + timedelta(hours=12))
    reminders.panel.discount[sid] = {"source": "near_expiry_renewal", "percent": "10"}
    assert scheduler(reminders).remind() == 1
    (notice,) = expiry_notices(reminders.db)
    assert (
        "Сейчас скидка на продление: 10%.\nПродление на 30 дней: 199,00 ₽ со скидкой."
        in notice.body
    )


def test_expired_subscription_gets_one_reminder_after_the_end(reminders):
    subscription(reminders, 1, now() - timedelta(hours=2))
    assert scheduler(reminders).remind() == 1
    assert scheduler(reminders).remind() == 0
    (notice,) = expiry_notices(reminders.db)
    assert notice.title == "Подписка завершилась" and notice.event_key.endswith(":expired")
    assert "Срок подписки закончился" in notice.body


def set_schedule(db, value):
    with db.transaction() as session:
        session.add(Setting(key="renewal_reminders", value=value))


# 80 hours is outside the default window; 60 hours is inside the 3-day stage. The three cases
# without a setting are regression guards: the default keeps the old 3d/1d schedule and passes
# on the old code too.
@pytest.mark.parametrize(
    "value,hours_left,stage",
    [
        (None, 80, None),
        (None, 60, "3d"),
        (None, 20, "1d"),
        ({"hours_before": [96, 6]}, 90, "4d"),
        ({"hours_before": [96, 6]}, 20, "4d"),
        ({"hours_before": [96, 6]}, 5, "6h"),
        ({"hours_before": [48]}, 60, None),
    ],
)
def test_reminder_schedule_comes_from_the_setting(reminders, value, hours_left, stage):
    if value is not None:
        set_schedule(reminders.db, value)
    subscription(reminders, 1, now() + timedelta(hours=hours_left))
    assert scheduler(reminders).remind() == (1 if stage else 0)
    assert [notice.event_key.rsplit(":", 1)[1] for notice in expiry_notices(reminders.db)] == (
        [stage] if stage else []
    )


@pytest.mark.parametrize(
    "value",
    [
        {"hours_before": []},
        {"hours_before": [0, 24]},
        {"hours_before": [721]},
        {"hours_before": [24, 24]},
        {"hours_before": ["72"]},
        {"hours_before": [True]},
        {"hours_before": list(range(1, 12))},
        {"days": [3]},
        [72, 24],
    ],
)
def test_invalid_schedule_falls_back_to_the_default_with_a_warning(reminders, value, caplog):
    set_schedule(reminders.db, value)
    subscription(reminders, 1, now() + timedelta(hours=60))
    with caplog.at_level(logging.WARNING, logger="vless_shopbot_infrastructure.renewal_reminders"):
        assert scheduler(reminders).remind() == 1
    assert expiry_notices(reminders.db)[0].event_key.endswith(":3d")
    assert any("renewal_reminders" in record.getMessage() for record in caplog.records)


def test_queued_reminder_of_a_custom_stage_is_delivered_with_the_bot_renew_button(reminders):
    set_schedule(reminders.db, {"hours_before": [96]})
    sid = subscription(reminders, 1, now() + timedelta(hours=90))
    assert scheduler(reminders).remind() == 1
    sent = []
    service = NotificationService(
        reminders.db, reminders.config, telegram_transport=lambda *args: sent.append(args)
    )
    assert service.deliver_pending() == 1
    ((recipient, payload, _),) = sent
    assert recipient == "456" and payload["kind"] == "subscription_expiry"
    assert NotificationService._renewal_buttons(payload) == [
        [{"text": "🔄 Продлить подписку", "callback_data": "notice:renew:" + sid}]
    ]
    assert {"type": "bold", "children": [{"type": "text", "text": "Универсальный"}]} in payload[
        "nodes"
    ]


def unbound_subscription(context, account, *, status="active", dispute=False):
    sid = f"live-{account}"
    with context.db.transaction() as session:
        session.add(
            Subscription(
                id=sid,
                account_id=account,
                product_id="plan",
                status=status,
                expires_at=now() + timedelta(hours=20),
                environment="live",
            )
        )
        if dispute:
            session.add(Setting(key="dispute:" + sid, value={"enabled": True}))
    return sid


# Regression guards: HEAD never reminded these either (its re-check compared verified expiries).
@pytest.mark.parametrize(
    "status,dispute",
    [("revoked", False), ("active", True), ("provisioning_pending", False), ("revoked", True)],
)
def test_subscription_without_a_verified_expiry_gets_no_reminder(reminders, status, dispute):
    unbound_subscription(reminders, 1, status=status, dispute=dispute)
    assert scheduler(reminders).remind() == 0
    assert expiry_notices(reminders.db) == []
    assert reminders.panel.reads == []


def test_queued_reminder_is_cancelled_once_the_subscription_has_no_verified_expiry(reminders):
    sid = unbound_subscription(reminders, 1, dispute=True)
    with reminders.db.transaction() as session:
        expiry = session.get(Subscription, sid).expires_at
        NotificationService(reminders.db, reminders.config).emit_in(
            session,
            1,
            f"expiry:{sid}:{expiry.isoformat()}:1d",
            "subscription_expiry",
            "Срок",
            "Текст",
        )
    delivered, sent = deliver(reminders)
    assert delivered == 0 and sent == []
    assert delivery_states(reminders.db) == [("cancelled", "subscription_expiry_changed")]


def test_the_once_a_minute_gate_is_kept_per_database(reminders, monkeypatch, tmp_path):
    import time

    monkeypatch.setattr(Scheduler, "REMIND_INTERVAL_SECONDS", 60)
    monkeypatch.setattr(time, "monotonic", lambda: 1000.0)
    other = Database("sqlite:///" + str(tmp_path / "other-shop.db"))
    Base.metadata.create_all(other.engine)
    try:
        passes = []
        schedule = Scheduler._reminder_schedule

        def counted(self):
            passes.append(self.db)
            return schedule(self)

        monkeypatch.setattr(Scheduler, "_reminder_schedule", counted)
        shops = [reminders.commerce, Commerce(other, local_test=True)]
        for commerce in shops + shops:
            Scheduler(commerce, reminders.config).remind()
        assert passes == [reminders.db, other]
    finally:
        other.engine.dispose()
