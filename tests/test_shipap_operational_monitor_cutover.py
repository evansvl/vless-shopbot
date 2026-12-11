"""Safe first run of the owner operations signal, which never ran in production (not in upstream).

The first pass writes a baseline. Records that were already older than the auto-resolve window
(24 hours) then are history: they stay in the admin queue but never alert the owner. Current
records are summed up in one message. SQLite as in test_shipap_operational_monitor.py.
"""

from datetime import datetime, timedelta

import test_shipap_operational_monitor as base
from sqlalchemy import select
from test_shipap_operational_monitor import add_delivery, alerts, at, checkout, review_job

from vless_shopbot_infrastructure.db import Notification, NotificationDelivery, Setting, now

jobs, monitor = base.jobs, base.monitor  # the shared SQLite fixtures
ALERT_BASELINE_KEY = "operational-alert-baseline"


def history(monitor):
    """Problems that piled up while nothing watched them."""
    long_ago = now() - timedelta(days=30)
    review_job(monitor.db, "old-review", long_ago)
    review_job(monitor.db, "old-stalled", long_ago, state="pending")
    checkout(monitor.db, "old-checkout", "manual_review", long_ago, review=True)
    checkout(monitor.db, "old-paid", "paid", long_ago)
    add_delivery(monitor.db, monitor.config, "old-delivery", timedelta(days=3))


def test_first_run_on_history_only_sends_nothing(monitor, monkeypatch):
    history(monitor)
    service = monitor.service
    assert service.snapshot()["counts"]["job"] == 2  # the admin queue still shows history
    # Older than the 25-hour scan window: neither acknowledged again nor counted.
    assert service.auto_acknowledge_deliveries() == 0
    assert service.notify_owner() == 0
    for hours in (2, 30, 24 * 7):
        at(monkeypatch, now() + timedelta(hours=hours))
        assert service.notify_owner() == 0
    assert alerts(monitor.db) == []
    with monitor.db.transaction() as session:
        assert session.get(Setting, ALERT_BASELINE_KEY) is not None


def test_first_run_sends_one_message_about_current_records_only(monitor, monkeypatch):
    history(monitor)
    review_job(monitor.db, "today", now() - timedelta(hours=20))
    checkout(monitor.db, "paid-now", "paid", now() - timedelta(minutes=20))
    service = monitor.service
    service.auto_acknowledge_deliveries()
    assert service.notify_owner() == 1
    assert service.notify_owner() == 0
    [body] = alerts(monitor.db)
    assert body.startswith(
        "Записей, требующих внимания: 2.\n"
        "Фоновые задачи: 1\n"
        "Заказы: 0\n"
        "Платёжные события: 0\n"
        "Операции провайдера: 0\n"
        "Доставка уведомлений: 0\n"
        "Оплаты в боте: 1\n\n"
    )
    # Later the current records grow old, history stays quiet and only a new record alerts.
    at(monkeypatch, now() + timedelta(days=3))
    assert service.notify_owner() == 0
    review_job(monitor.db, "new")
    assert service.notify_owner() == 1
    assert alerts(monitor.db)[-1].startswith("Записей, требующих внимания: 3.\nФоновые задачи: 2\n")


def test_baseline_is_kept_across_passes(monitor, monkeypatch):
    assert monitor.service.notify_owner() == 0
    with monitor.db.transaction() as session:
        started = session.get(Setting, ALERT_BASELINE_KEY).value["started_at"]
    at(monkeypatch, now() + timedelta(days=10))
    assert monitor.service.notify_owner() == 0
    with monitor.db.transaction() as session:
        assert session.get(Setting, ALERT_BASELINE_KEY).value["started_at"] == started
    # A record that is a day older than the baseline is history even after ten days.
    review_job(monitor.db, "before-baseline", datetime.fromisoformat(started) - timedelta(hours=25))
    assert monitor.service.notify_owner() == 0
    review_job(monitor.db, "after-baseline", now() + timedelta(days=9))
    assert monitor.service.notify_owner() == 1


def test_first_alert_is_not_counted_as_its_own_reason(monitor, monkeypatch):
    review_job(monitor.db, "today")
    assert monitor.service.notify_owner() == 1
    with monitor.db.transaction() as session:
        alert = session.scalar(select(Notification).where(Notification.kind == "operational_alert"))
        for delivery in session.scalars(
            select(NotificationDelivery).where(NotificationDelivery.notification_id == alert.id)
        ):
            delivery.state = "review"
    at(monkeypatch, now() + timedelta(hours=2))
    assert monitor.service.notify_owner() == 0
