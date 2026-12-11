"""Owner signal on a long queue: new records past the display limit, «Решено» for checkouts,
and a bounded delivery scan (not in upstream). SQLite as in test_shipap_operational_monitor.py.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest
import test_shipap_operational_monitor as base
from sqlalchemy import event, select
from test_shipap_background_jobs import ACCOUNT
from test_shipap_operational_monitor import add_delivery, alerts, at, checkout, review_job

from shop_bot.port.models import Checkout, CheckoutEvent
from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.admin import Admin
from vless_shopbot_infrastructure.db import Audit, Setting, now

jobs, monitor = base.jobs, base.monitor  # the shared SQLite fixtures


# New records beyond the 200 displayed ones


def test_new_records_alert_even_when_more_than_200_are_open(monitor, monkeypatch):
    start = now()
    for index in range(201):
        review_job(monitor.db, f"old{index:03d}", start - timedelta(hours=1, seconds=index))
    assert monitor.service.notify_owner() == 1
    at(monkeypatch, start + timedelta(hours=2))
    review_job(monitor.db, "brand-new", start + timedelta(hours=2))
    checkout(monitor.db, "new-review", "manual_review", start + timedelta(hours=2), review=True)
    assert monitor.service.notify_owner() == 1
    assert alerts(monitor.db)[-1].startswith(
        "Записей, требующих внимания: 203.\nФоновые задачи: 202\n"
    )
    assert len(monitor.service.snapshot(limit=500)["items"]) == 200  # the display stays capped


# «Решено» for a checkout held for review


def admin(monitor):
    accounts = SimpleNamespace(db=monitor.db, settings=monitor.config)
    return Admin(SimpleNamespace(db=monitor.db, accounts=accounts), guard=None)


def checkout_row(monitor, identifier):
    rows = [item for item in monitor.service.snapshot()["items"] if item["reference"] == identifier]
    return rows[0] if rows else None


def test_owner_closes_a_refunded_checkout_until_it_changes_again(monitor, monkeypatch):
    checkout(monitor.db, "refunded", "fulfilled", review=True)
    with monitor.db.transaction() as session:
        session.get(Checkout, "refunded").provider_status = "refunded"
    row = checkout_row(monitor, "refunded")
    assert row["can_acknowledge"] is True
    result = admin(monitor).acknowledge_checkout(
        ACCOUNT, "refunded", row["ack_token"], "Возврат сделан."
    )
    assert result == {
        "checkout_id": "refunded",
        "acknowledged": True,
        "checkout_state": "fulfilled",
    }
    assert checkout_row(monitor, "refunded") is None
    assert monitor.service.snapshot()["counts"]["checkout"] == 0
    # Repeating the same «Решено» is harmless and writes one audit row only.
    admin(monitor).acknowledge_checkout(ACCOUNT, "refunded", row["ack_token"], "Возврат сделан.")
    with monitor.db.transaction() as session:
        audits = session.scalars(select(Audit).where(Audit.target == "refunded")).all()
        assert [audit.action for audit in audits] == ["checkout_reviewed"]
        assert session.get(Setting, "checkout-review:refunded").value["actor_id"] == str(ACCOUNT)
        # A later chargeback is a new fact: the checkout is a signal again.
        checkout_record = session.get(Checkout, "refunded")
        checkout_record.provider_status = "chargeback"
        session.add(CheckoutEvent(checkout_id="refunded", status="chargeback"))
    assert checkout_row(monitor, "refunded")["can_acknowledge"] is True
    assert monitor.service.notify_owner() == 1


def test_checkout_acknowledgement_rejects_a_stale_token_and_a_stuck_payment(monitor):
    checkout(monitor.db, "manual", "manual_review", review=True)
    checkout(monitor.db, "stuck", "paid", now() - timedelta(hours=1))
    token = checkout_row(monitor, "manual")["ack_token"]
    with monitor.db.transaction() as session:
        session.get(Checkout, "manual").last_error = "provisioning_review_required"
    with pytest.raises(DomainError) as stale:
        admin(monitor).acknowledge_checkout(ACCOUNT, "manual", token, "Проверено.")
    assert stale.value.code == "operation_review_stale"
    stuck = checkout_row(monitor, "stuck")
    assert stuck["can_acknowledge"] is False and stuck["ack_token"] is None
    with monitor.db.transaction() as session:
        from vless_shopbot_infrastructure.operational_monitor import checkout_review_token

        stuck_token = checkout_review_token(session.get(Checkout, "stuck"))
    with pytest.raises(DomainError):
        admin(monitor).acknowledge_checkout(ACCOUNT, "stuck", stuck_token, "Проверено.")
    assert monitor.service.snapshot()["counts"]["checkout"] == 2


def test_only_staff_can_close_a_checkout(monitor):
    checkout(monitor.db, "manual", "manual_review", review=True)
    token = checkout_row(monitor, "manual")["ack_token"]
    monitor.config.owner_id = None
    monitor.config.current_admin_ids = lambda: ()
    with pytest.raises(DomainError):
        admin(monitor).acknowledge_checkout(ACCOUNT, "manual", token, "Проверено.")
    with monitor.db.transaction() as session:
        assert session.get(Setting, "checkout-review:manual") is None


# Old review deliveries are not rescanned every pass


def test_review_deliveries_older_than_25_hours_are_not_scanned(monitor):
    add_delivery(monitor.db, monitor.config, "old", timedelta(hours=26))
    add_delivery(monitor.db, monitor.config, "recent", timedelta(hours=23))
    add_delivery(monitor.db, monitor.config, "old-pending", timedelta(hours=26), state="pending")
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "v11_notification_deliveries" in statement:
            statements.append(statement)

    event.listen(monitor.db.engine, "before_cursor_execute", record)
    try:
        assert monitor.service.auto_acknowledge_deliveries() == 0
        snapshot = monitor.service.snapshot()
    finally:
        event.remove(monitor.db.engine, "before_cursor_execute", record)
    # A pending delivery stays a signal at any age; an old review one is outside the scan.
    assert sorted(
        item["reference"] for item in snapshot["items"] if item["kind"] == "delivery"
    ) == [
        "old-pending",
        "recent",
    ]
    with monitor.db.transaction() as session:
        assert session.get(Setting, "delivery-review:old") is None
    # Every query that applies the review digest also carries the lower time bound.
    digest = [statement for statement in statements if "sha256(" in statement]
    assert digest and all(statement.count("available_at >") >= 1 for statement in digest)
