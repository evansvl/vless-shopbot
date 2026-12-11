"""Owner signal «Операции требуют внимания» (ported from shipap 00705c1, f5d6a2a, 6ab4572).

Upstream runs tests/integration/test_operational_monitor.py and test_operational_auto_resolve.py
on PostgreSQL. Here the real OperationalMonitor runs on the SQLite fixture of
test_shipap_background_jobs.py. SQLite keeps whole seconds in the delivery-review digest, so the
delivery rows below carry whole-second timestamps. Checkouts (shop_checkouts) are ours: upstream
watches ProviderOperation, which the shop bot does not use for its payments. Stale deliveries
are 24.5 hours old instead of upstream's 2 days: ours scan only the last 25 hours.
"""

import asyncio
import logging
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import test_shipap_background_jobs as background
from sqlalchemy import func, select
from test_shipap_background_jobs import ACCOUNT, TELEGRAM

from shop_bot.port.models import Checkout, CheckoutEvent
from vless_shopbot_infrastructure import operational_monitor
from vless_shopbot_infrastructure.db import (
    Audit,
    Job,
    Notification,
    NotificationDelivery,
    Order,
    Setting,
    now,
)
from vless_shopbot_infrastructure.notifications import NotificationService
from vless_shopbot_infrastructure.operational_monitor import OperationalMonitor

jobs = background.jobs  # the shared SQLite fixture


@pytest.fixture
def monitor(jobs):
    jobs.config.owner_id = str(TELEGRAM)
    jobs.config.current_admin_ids = lambda: (str(TELEGRAM),)
    return SimpleNamespace(
        db=jobs.db, config=jobs.config, service=OperationalMonitor(jobs.db, jobs.config)
    )


def review_job(db, identifier, at=None, state="review"):
    with db.transaction() as session:
        session.add(
            Job(
                id=identifier,
                key=identifier,
                kind="provision",
                account_id=ACCOUNT,
                payload={"order_id": "order-" + identifier},
                state=state,
                available_at=at or now(),
            )
        )


def checkout(db, identifier, state, created_at=None, *, review=False, events=()):
    with db.transaction() as session:
        session.add(
            Order(
                id=identifier,
                account_id=ACCOUNT,
                quote_id="quote-" + identifier,
                idempotency_key=uuid4().hex,
                amount=100,
                currency="RUB",
                created_at=created_at or now(),
            )
        )
        session.add(
            Checkout(
                id=identifier,
                provider="yookassa",
                context="shop",
                amount_minor=10000,
                currency="RUB",
                state=state,
                review=review,
                created_at=created_at or now(),
            )
        )
        for status, at in events:
            session.add(CheckoutEvent(checkout_id=identifier, status=status, received_at=at))


def alerts(db):
    with db.transaction() as session:
        return list(
            session.scalars(
                select(Notification.body)
                .where(Notification.kind == "operational_alert")
                .order_by(Notification.created_at)
            )
        )


def at(monkeypatch, moment):
    monkeypatch.setattr(operational_monitor, "now", lambda: moment)


# Upstream test_operational_monitor.py, adapted


def test_owner_alert_counts_every_category_and_is_sent_once(monitor):
    review_job(monitor.db, "review")
    assert monitor.service.notify_owner() == 1
    assert monitor.service.notify_owner() == 0
    with monitor.db.transaction() as session:
        notice = session.scalar(
            select(Notification).where(Notification.kind == "operational_alert")
        )
        assert notice.account_id == ACCOUNT and notice.audience == "owner"
        assert notice.title == "Операции требуют внимания"
        # No button: the queue link is in the text, and only with a public HTTPS address
        # (test_operations_queue.py); this config has none.
        assert notice.target is None and notice.actions == []
        marker = session.get(Setting, "operational-alert:" + str(ACCOUNT))
        assert marker.value["labels"] == ["job:review:review"]
    assert notice.body == (
        "Записей, требующих внимания: 1.\n"
        "Фоновые задачи: 1\n"
        "Заказы: 0\n"
        "Платёжные события: 0\n"
        "Операции провайдера: 0\n"
        "Доставка уведомлений: 0\n"
        "Оплаты в боте: 0\n\n"
        "Счётчики показывают количество записей. Один заказ может учитываться в нескольких категориях.\n\n"
        "Последние записи:\n"
        "Фоновая задача review · на проверке · 0 мин\n\n"
        "Повтор выдачи доступа не выполняет повторное списание денег."
    )
    assert "—" not in notice.body


def test_unchanged_queue_is_not_repeated_hourly_and_own_alert_delivery_is_ignored(
    monitor, monkeypatch
):
    review_job(monitor.db, "review")
    assert monitor.service.notify_owner() == 1
    at(monkeypatch, now() + timedelta(hours=2))
    with monitor.db.transaction() as session:
        # The previous alert's own Telegram outcome became unknown: not a new reason to alert.
        alert = session.scalar(select(Notification).where(Notification.kind == "operational_alert"))
        session.add(
            NotificationDelivery(
                notification_id=alert.id,
                channel="email",
                recipient="owner@example.test",
                state="review",
                last_error="delivery_outcome_unknown",
            )
        )
    assert monitor.service.notify_owner() == 0
    review_job(monitor.db, "another")
    assert monitor.service.notify_owner() == 1


# Ours: the alert lists the newest records under the link to the queue page


def test_alert_lists_the_ten_newest_records_and_the_rest_as_a_number(monitor):
    start = now()
    for index in range(11):
        review_job(
            monitor.db, f"j{index:02d}-{uuid4()}", start - timedelta(hours=2 * index, minutes=1)
        )
    checkout(monitor.db, "3f2a91c4-0000-4000-8000-000000000000", "manual_review", review=True)
    checkout(monitor.db, "paid-0000", "paid", start - timedelta(hours=3, minutes=5))
    assert monitor.service.notify_owner() == 1
    [body] = alerts(monitor.db)
    lines = body.split("Последние записи:\n")[1].split("\n")
    assert lines[0] == "Оплата в боте 3f2a91 · на проверке · 0 мин"
    # Ids are cut to six characters; newest first.
    assert lines[1].startswith("Фоновая задача j00-") and lines[1].endswith(
        " · на проверке · 1 мин"
    )
    assert lines[2].startswith("Фоновая задача j01-") and lines[2].endswith(" · 2 ч")
    assert lines[3] == "Оплата в боте paid-0 · оплачено, доступ не выдан · 3 ч"
    assert lines[9].startswith("Фоновая задача j07-")
    assert lines[10:] == [
        "И ещё 3.",
        "",
        "Повтор выдачи доступа не выполняет повторное списание денег.",
    ]
    assert "—" not in body and "admin" not in body
    assert [
        operational_monitor.alert_age(seconds) for seconds in (59, 3600, 47 * 3600, 49 * 3600)
    ] == [
        "0 мин",
        "1 ч",
        "47 ч",
        "2 дн.",
    ]


# Ours: cadence of repeats


def test_new_record_repeats_the_alert_at_most_once_an_hour(monitor, monkeypatch):
    start = now()
    review_job(monitor.db, "first")
    assert monitor.service.notify_owner() == 1
    at(monkeypatch, start + timedelta(minutes=10))
    review_job(monitor.db, "second")
    assert monitor.service.notify_owner() == 0  # new record, but the last alert is 10 minutes old
    at(monkeypatch, start + timedelta(minutes=61))
    assert monitor.service.notify_owner() == 1
    for minutes in (62, 130, 300):
        at(monkeypatch, start + timedelta(minutes=minutes))
        assert monitor.service.notify_owner() == 0  # same two records: no hourly repeat
    [_, second] = alerts(monitor.db)
    assert second.startswith("Записей, требующих внимания: 2.\nФоновые задачи: 2\n")


def test_resolved_records_do_not_alert_but_a_returning_one_does(monitor, monkeypatch):
    start = now()
    review_job(monitor.db, "first")
    review_job(monitor.db, "second")
    assert monitor.service.notify_owner() == 1
    at(monkeypatch, start + timedelta(hours=2))
    with monitor.db.transaction() as session:
        session.get(Job, "second").state = "done"
    assert monitor.service.notify_owner() == 0  # a shrinking queue is not news
    at(monkeypatch, start + timedelta(hours=3))
    with monitor.db.transaction() as session:
        session.get(Job, "second").state = "review"
    assert monitor.service.notify_owner() == 1


def test_alert_needs_a_current_owner(monitor):
    """Regression guard: passes on the old code too; the reworked loop must keep it."""
    review_job(monitor.db, "review")
    monitor.config.owner_id = None
    monitor.config.current_admin_ids = lambda: ()
    assert monitor.service.notify_owner() == 0
    assert alerts(monitor.db) == []


# Ours: shop checkouts


def test_checkouts_that_need_review_or_are_stuck_are_signals(monitor):
    old, fresh = now() - timedelta(minutes=30), now() - timedelta(minutes=5)
    checkout(monitor.db, "manual", "manual_review", fresh, review=True)
    checkout(monitor.db, "refunded-after-access", "fulfilled", fresh, review=True)
    checkout(monitor.db, "paid-stuck", "paid", old - timedelta(days=1), events=[("paid", old)])
    checkout(monitor.db, "provisioning-stuck", "provisioning", old)
    checkout(monitor.db, "unknown-stuck", "unknown", old)
    # Not signals: still within 15 minutes, waiting for the customer, or finished.
    checkout(monitor.db, "paid-just-now", "paid", old - timedelta(days=1), events=[("paid", fresh)])
    checkout(monitor.db, "pending", "pending", old - timedelta(days=1))
    checkout(monitor.db, "fulfilled", "fulfilled", old)
    checkout(monitor.db, "canceled", "canceled", old)
    snapshot = monitor.service.snapshot()
    assert snapshot["counts"]["checkout"] == 5
    rows = {item["reference"]: item for item in snapshot["items"] if item["kind"] == "checkout"}
    assert set(rows) == {
        "manual",
        "refunded-after-access",
        "paid-stuck",
        "provisioning-stuck",
        "unknown-stuck",
    }
    assert rows["manual"]["reason"] == "Оплата требует ручной сверки."
    assert rows["paid-stuck"]["reason"] == "Оплата получена, выдача доступа задерживается."
    assert (
        rows["unknown-stuck"]["reason"] == "Результат создания счёта неизвестен, требуется сверка."
    )
    assert rows["paid-stuck"]["order_id"] == "paid-stuck"
    assert "target" not in rows["paid-stuck"]
    assert 29 * 60 <= rows["paid-stuck"]["age_seconds"] <= 31 * 60  # since the paid event
    # Only a checkout held for review can be closed by the owner; a stuck payment cannot.
    assert {key for key, row in rows.items() if row["can_acknowledge"]} == {
        "manual",
        "refunded-after-access",
    }


def test_checkout_in_review_alerts_the_owner(monitor):
    checkout(monitor.db, "manual", "manual_review", review=True)
    assert monitor.service.notify_owner() == 1
    [body] = alerts(monitor.db)
    assert "Записей, требующих внимания: 1." in body and "Оплаты в боте: 1\n" in body


# Upstream test_operational_auto_resolve.py (delivery part)


def add_delivery(db, config, identifier, age, state="review"):
    with db.transaction() as session:
        notice = NotificationService(db, config).emit_in(
            session, ACCOUNT, "auto-" + identifier, "security", "Событие", "Текст", channel="email"
        )
        session.add(
            NotificationDelivery(
                id=identifier,
                notification_id=notice.id,
                channel="telegram",
                recipient="900000001",
                state=state,
                attempts=1,
                available_at=now().replace(microsecond=0) - age,
                last_error="telegram_rejected",
            )
        )


def delivery_values(db, identifier):
    with db.transaction() as session:
        row = session.get(NotificationDelivery, identifier)
        return {column.name: getattr(row, column.name) for column in row.__table__.columns}


def test_stale_delivery_reviews_are_acknowledged_without_resend(monitor):
    add_delivery(monitor.db, monitor.config, "stale", timedelta(hours=24, minutes=30))
    add_delivery(monitor.db, monitor.config, "fresh", timedelta(hours=2))
    before = delivery_values(monitor.db, "stale")
    service = monitor.service
    assert service.snapshot()["counts"]["delivery"] == 2
    assert service.auto_acknowledge_deliveries() == 1
    assert service.auto_acknowledge_deliveries() == 0
    snapshot = service.snapshot()
    assert snapshot["counts"]["delivery"] == 1
    assert [item["reference"] for item in snapshot["items"]] == ["fresh"]
    assert delivery_values(monitor.db, "stale") == before
    with monitor.db.transaction() as session:
        marker = session.get(Setting, "delivery-review:stale")
        assert marker.value["actor_id"] == "system" and marker.value["automatic"] is True
        assert "900000001" not in str(marker.value)
        audits = session.scalars(select(Audit).where(Audit.target == "stale")).all()
        assert len(audits) == 1 and audits[0].actor_id is None
        assert "—" not in audits[0].reason
        assert (
            session.scalar(select(func.count()).select_from(Audit).where(Audit.target == "fresh"))
            == 0
        )


def test_changed_delivery_after_auto_acknowledge_is_a_signal_again(monitor):
    add_delivery(monitor.db, monitor.config, "changed", timedelta(hours=24, minutes=30))
    service = monitor.service
    assert service.auto_acknowledge_deliveries() == 1
    with monitor.db.transaction() as session:
        session.get(NotificationDelivery, "changed").attempts = 2
    assert service.snapshot()["counts"]["delivery"] == 1
    assert service.auto_acknowledge_deliveries() == 1
    assert service.snapshot()["counts"]["delivery"] == 0


def test_pending_deliveries_are_never_auto_acknowledged(monitor):
    add_delivery(monitor.db, monitor.config, "pending", timedelta(days=2), state="pending")
    service = monitor.service
    assert service.auto_acknowledge_deliveries() == 0
    assert service.snapshot()["counts"]["delivery"] == 1


# Runtime.work wiring (upstream calls both from the worker, which production does not run)


def test_runtime_work_runs_the_operations_signal_with_error_isolation(monkeypatch, caplog):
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

    calls, order = Counter(), []

    def recorder(name, failure=None):
        def run(*args, **kwargs):
            calls[name] += 1
            order.append(name)
            if failure:
                raise failure
            return 0

        return run

    class Monitor:
        def __init__(self, db, settings):
            assert (db, settings) == (rt.db, rt.settings)
            self.auto_acknowledge_deliveries = recorder("acknowledge", RuntimeError("database"))
            self.notify_owner = recorder("notify")

    class Quiet:
        def __init__(self, *args):
            pass

        def __getattr__(self, name):
            return recorder("other")

    monkeypatch.setattr(operational_monitor, "OperationalMonitor", Monitor)
    for module, name in (
        (panel_contacts, "PanelContactSync"),
        (subscription_engagement, "SubscriptionEngagement"),
        (subscription_archive, "DeferredArchiveOwnerNotices"),
        (scheduler, "Scheduler"),
        (broadcasts, "BroadcastService"),
    ):
        monkeypatch.setattr(module, name, Quiet)

    rt = Runtime.__new__(Runtime)
    rt.lock, rt.db, rt.settings = Lifecycle(), object(), object()
    rt.commerce = SimpleNamespace(
        run_jobs=recorder("other"),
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
        if slept[60] >= 2:
            raise Stop
        await real_sleep(0.01)

    monkeypatch.setattr(
        runtime_module,
        "asyncio",
        SimpleNamespace(sleep=sleep, create_task=asyncio.create_task, gather=asyncio.gather),
    )
    with caplog.at_level(logging.ERROR), pytest.raises(Stop):
        asyncio.run(rt.work())
    # Once per events pass (60 s); a failing acknowledgement does not skip the alert after it.
    assert calls["acknowledge"] == calls["notify"] == 2
    assert [name for name in order if name in {"acknowledge", "notify"}] == [
        "acknowledge",
        "notify",
    ] * 2
    assert "task=events error_type=RuntimeError" in caplog.text
