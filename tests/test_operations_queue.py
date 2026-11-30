"""Standalone operations queue over the monitor snapshot and the «Решено» markers (plan 3.5).

SQLite as in test_shipap_operational_monitor.py. SQLite keeps whole seconds in the review digest,
so the records below carry whole-second timestamps.
"""

import hashlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import test_shipap_operational_monitor as base
from sqlalchemy import create_engine, event, func, make_url, select, text
from sqlalchemy.orm import sessionmaker
from test_shipap_background_jobs import ACCOUNT, TELEGRAM
from test_shipap_operational_monitor import add_delivery, alerts, at, checkout

from shop_bot.port.models import Checkout
from sunrise_core.errors import DomainError
from sunrise_core.operations import OperationFilter, Resolution, since_param, to_json
from sunrise_infrastructure.admin import Admin
from sunrise_infrastructure.db import (
    Account,
    Audit,
    Database,
    Inbox,
    Job,
    NotificationDelivery,
    Order,
    ProviderOperation,
    Quote,
    Setting,
    now,
)
from sunrise_infrastructure.notifications import NotificationService
from sunrise_infrastructure.operational_monitor import job_review_token, order_review_token
from sunrise_infrastructure.operations_queue import StandaloneOperationsQueue

jobs, monitor = base.jobs, base.monitor  # the shared SQLite fixtures


def second(delta=timedelta()):
    return now().replace(microsecond=0) - delta


def add_job(db, identifier, age=timedelta(minutes=1), state="review"):
    with db.transaction() as session:
        session.add(
            Job(
                id=identifier,
                key="provision:" + identifier,
                kind="provision",
                account_id=ACCOUNT,
                payload={"order_id": "order-" + identifier},
                state=state,
                attempts=1,
                last_error="panel_unavailable",
                available_at=second(age),
            )
        )


def add_order(db, identifier, age=timedelta(minutes=2), status="reconciliation_required"):
    with db.transaction() as session:
        session.add(
            Order(
                id=identifier,
                account_id=ACCOUNT,
                quote_id="quote-" + identifier,
                idempotency_key=uuid4().hex,
                status=status,
                amount=100,
                currency="RUB",
                created_at=second(age),
            )
        )


def add_event(db, identifier, age=timedelta(minutes=3)):
    with db.transaction() as session:
        session.add(
            Inbox(
                id=identifier,
                event_key="platega:" + identifier,
                payload={"source": "webhook"},
                state="review",
                created_at=second(age),
                available_at=second(age),
            )
        )


def add_provider_operation(db, identifier, age=timedelta(minutes=4)):
    add_order(db, "po-order-" + identifier, age, status="awaiting_payment")
    with db.transaction() as session:
        session.add(
            ProviderOperation(
                id=identifier,
                order_id="po-order-" + identifier,
                terminal="main",
                state="outcome_unknown",
                request={"provider": "platega"},
            )
        )


def every_kind(monitor):
    add_job(monitor.db, "job-1")
    add_order(monitor.db, "order-1")
    add_event(monitor.db, "event-1")
    add_provider_operation(monitor.db, "operation-1")
    add_delivery(monitor.db, monitor.config, "delivery-1", timedelta(minutes=5))
    checkout(monitor.db, "checkout-1", "manual_review", second(timedelta(minutes=6)), review=True)


IDS = {
    "job": "job-1",
    "order": "order-1",
    "payment_event": "event-1",
    "provider_operation": "operation-1",
    "delivery": "delivery-1",
    "checkout": "checkout-1",
}


def queue(monitor, viewer=ACCOUNT):
    accounts = SimpleNamespace(db=monitor.db, settings=monitor.config)
    admin = Admin(SimpleNamespace(db=monitor.db, accounts=accounts), guard=None)
    return StandaloneOperationsQueue(admin, viewer)


def resolve(service, kind, identifier, comment="Проверено.", token=None, actor=ACCOUNT):
    detail = service.get(kind, identifier)
    return service.resolve(
        Resolution(
            kind=kind,
            id=identifier,
            token=token or detail.record.token,
            actor=actor,
            comment=comment,
        )
    )


def audits(monitor, identifier):
    with monitor.db.transaction() as session:
        return session.scalars(
            select(Audit).where(Audit.target == identifier).order_by(Audit.created_at)
        ).all()


def test_queue_lists_every_kind_with_details(monitor):
    every_kind(monitor)
    page = queue(monitor).list(OperationFilter())
    assert [record.kind for record in page.records] == [
        "job",
        "order",
        "payment_event",
        "provider_operation",
        "delivery",
        "checkout",
    ]
    assert page.counts == dict.fromkeys(IDS, 1)
    assert page.next_cursor is None and page.truncated is False and page.recent == ()
    assert all(record.can_resolve and record.token for record in page.records)
    details = {record.kind: dict(record.details) for record in page.records}
    assert details["job"] == {
        "Полный id": "job-1",
        "Заказ": "order-job-1",
        "Код состояния": "review",
        "Тип задачи": "provision",
        "Попыток": "1",
        "Последняя ошибка": "panel_unavailable",
    }
    assert details["checkout"]["Сумма"] == "100.00 RUB"
    assert details["delivery"]["Канал"] == "telegram"
    # The customer's address never reaches the page.
    assert "900000001" not in str(to_json(page))
    payload = to_json(page)["records"][0]
    assert payload["short_id"] == "job-1" and payload["age_label"] == "1 мин"


@pytest.mark.parametrize("kind", list(IDS))
def test_resolved_record_leaves_the_queue_with_a_journal_entry(monitor, kind):
    every_kind(monitor)
    service = queue(monitor)
    identifier = IDS[kind]
    with monitor.db.transaction() as session:
        before = {
            "jobs": session.scalars(select(Job.state)).all(),
            "orders": session.scalars(select(Order.status).order_by(Order.id)).all(),
            "checkouts": session.scalars(select(Checkout.state)).all(),
            "operations": session.scalars(select(ProviderOperation.state)).all(),
            "deliveries": session.scalars(select(NotificationDelivery.state)).all(),
        }
    entry = resolve(service, kind, identifier, "Сверил с провайдером.")
    assert (entry.kind, entry.id, entry.actor) == (kind, identifier, str(ACCOUNT))
    assert entry.actor_label == f"Telegram {TELEGRAM}" and entry.comment == "Сверил с провайдером."
    page = service.list(OperationFilter())
    assert [(item.kind, item.id) for item in page.recent] == [(kind, identifier)]
    # SQLite casts NUMERIC without its scale («100», not «100.00»): the provider operation digest
    # carries the order amount and matches only on PostgreSQL, as upstream tests it.
    if kind != "provider_operation":
        assert identifier not in {record.id for record in page.records}
        assert page.counts[kind] == 0 and sum(page.counts.values()) == 5
        # The closed record is still readable: who closed it and when.
        closed = service.get(kind, identifier)
        assert closed.record.resolved is True and closed.record.can_resolve is False
        assert closed.journal == (entry,) and to_json(closed)["record"]["resolved"] is True
    [audit] = audits(monitor, identifier)
    assert audit.actor_id == ACCOUNT and audit.reason == "Сверил с провайдером."
    # «Решено» changes nothing about money or access.
    with monitor.db.transaction() as session:
        assert {
            "jobs": session.scalars(select(Job.state)).all(),
            "orders": session.scalars(select(Order.status).order_by(Order.id)).all(),
            "checkouts": session.scalars(select(Checkout.state)).all(),
            "operations": session.scalars(select(ProviderOperation.state)).all(),
            "deliveries": session.scalars(select(NotificationDelivery.state)).all(),
        } == before
    # A repeated «Решено» with the same token is harmless and writes no second entry.
    token = _token_from_marker(monitor, kind, identifier)
    assert resolve(service, kind, identifier, token=token) == entry
    assert len(audits(monitor, identifier)) == 1


def _token_from_marker(monitor, kind, identifier):
    prefix = {
        "job": "job-review:",
        "order": "order-review:",
        "payment_event": "inbox-review:",
        "provider_operation": "op-review:",
        "delivery": "delivery-review:",
        "checkout": "checkout-review:",
    }[kind]
    with monitor.db.transaction() as session:
        binding = session.get(Setting, prefix + identifier).value["binding"]
    return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()


def change(monitor, kind, identifier):
    """A new fact about the record after the owner saw it."""
    with monitor.db.transaction() as session:
        if kind == "job":
            session.get(Job, identifier).attempts += 1
        elif kind == "order":
            session.get(Order, identifier).subscription_id = "sub-expired"
        else:
            session.get(Inbox, identifier).last_error = "amount_mismatch"


@pytest.mark.parametrize("kind", ["job", "order", "payment_event"])
def test_stale_token_is_rejected_and_writes_nothing(monitor, kind):
    every_kind(monitor)
    service = queue(monitor)
    identifier = IDS[kind]
    token = service.get(kind, identifier).record.token
    change(monitor, kind, identifier)
    with pytest.raises(DomainError) as stale:
        resolve(service, kind, identifier, token=token)
    assert (stale.value.code, stale.value.status) == ("operation_review_stale", 409)
    assert stale.value.message == "Запись изменилась. Обновите очередь и проверьте её заново."
    assert audits(monitor, identifier) == []
    with monitor.db.transaction() as session:
        assert (
            session.scalar(
                select(func.count()).select_from(Setting).where(Setting.key.like("%-review:%"))
            )
            == 0
        )
    assert service.get(kind, identifier).record.token != token


@pytest.mark.parametrize("kind", ["job", "order", "payment_event"])
def test_resolved_record_comes_back_when_it_changes(monitor, kind):
    every_kind(monitor)
    service = queue(monitor)
    identifier = IDS[kind]
    resolve(service, kind, identifier, "Жду провайдера.")
    assert service.get(kind, identifier).record.resolved is True
    change(monitor, kind, identifier)
    detail = service.get(kind, identifier)
    assert detail.record.can_resolve is True
    # The earlier «Решено» stays in the record's journal: who closed it, when, and why.
    [entry] = detail.journal
    assert entry.comment == "Жду провайдера." and entry.actor == str(ACCOUNT)
    resolve(service, kind, identifier, "")
    assert [audit.reason for audit in audits(monitor, identifier)] == ["Жду провайдера.", ""]


def test_records_that_close_themselves_cannot_be_resolved(monitor):
    add_delivery(monitor.db, monitor.config, "pending", timedelta(hours=1), state="pending")
    checkout(monitor.db, "stuck", "paid", second(timedelta(hours=1)))
    service = queue(monitor)
    for kind, identifier in (("delivery", "pending"), ("checkout", "stuck")):
        record = service.get(kind, identifier).record
        assert record.can_resolve is False and record.token is None
        with pytest.raises(DomainError) as error:
            resolve(service, kind, identifier, token="x" * 64)
        assert error.value.code == "operation_not_resolvable"
    assert audits(monitor, "pending") == audits(monitor, "stuck") == []


def test_records_outside_the_queue_cannot_be_marked(monitor):
    """«Решено» checks the queue condition itself, not only the state and the token."""
    add_order(monitor.db, "paid-order", status="paid")  # a normal paid order
    add_job(monitor.db, "fresh-pending", timedelta(minutes=5), state="pending")  # not stuck yet
    add_job(monitor.db, "stuck-pending", timedelta(minutes=20), state="pending")
    with monitor.db.transaction() as session:
        session.add(  # a job kind the queue does not watch
            Job(
                id="broadcast-1",
                key="broadcast-1",
                kind="broadcast",
                account_id=ACCOUNT,
                payload={},
                state="review",
                available_at=second(),
            )
        )
    service = queue(monitor)
    admin = service.admin
    with monitor.db.transaction() as session:
        tokens = {
            "paid-order": order_review_token(session.get(Order, "paid-order")),
            "fresh-pending": job_review_token(session.get(Job, "fresh-pending")),
            "broadcast-1": job_review_token(session.get(Job, "broadcast-1")),
        }
    for kind, identifier, acknowledge in (
        ("order", "paid-order", admin.acknowledge_order),
        ("job", "fresh-pending", admin.acknowledge_job),
        ("job", "broadcast-1", admin.acknowledge_job),
    ):
        assert service.get(kind, identifier) is None
        with pytest.raises(DomainError) as error:
            service.resolve(
                Resolution(kind=kind, id=identifier, token=tokens[identifier], actor=ACCOUNT)
            )
        assert (error.value.code, error.value.status) == ("operation_review_stale", 409)
        with pytest.raises(DomainError) as direct:
            acknowledge(ACCOUNT, identifier, tokens[identifier], "Проверено.")
        assert direct.value.code == "operation_review_stale"
        assert audits(monitor, identifier) == []
    with monitor.db.transaction() as session:
        assert (
            session.scalars(select(Setting.key).where(Setting.key.like("%-review:%"))).all() == []
        )
    # A pending job is in the queue once it has waited 15 minutes, and then it can be closed.
    assert resolve(service, "job", "stuck-pending").id == "stuck-pending"


def test_closed_record_answers_only_a_repeat_of_its_resolution(monitor):
    add_job(monitor.db, "job-1")
    service = queue(monitor)
    first = resolve(service, "job", "job-1", "Первое.")
    closed = service.get("job", "job-1")
    repeat = Resolution(
        kind="job", id="job-1", token=closed.record.token, actor=ACCOUNT, comment="Повтор."
    )
    assert service.resolve(repeat) == first
    with pytest.raises(DomainError) as other:
        service.resolve(Resolution(kind="job", id="job-1", token="0" * 64, actor=ACCOUNT))
    assert other.value.code == "operation_review_stale"
    assert len(audits(monitor, "job-1")) == 1
    # Finished meanwhile: out of the queue on its own, the old «Решено» no longer holds.
    with monitor.db.transaction() as session:
        session.get(Job, "job-1").state = "done"
    done = service.get("job", "job-1")
    assert done.record.resolved is False and done.record.token is None and done.journal == (first,)
    with pytest.raises(DomainError) as stale:
        service.resolve(repeat)
    assert stale.value.code == "operation_review_stale"
    assert len(audits(monitor, "job-1")) == 1


def test_only_the_shown_page_is_looked_up(monitor):
    """Ids and times for the whole queue, per-record lookups only for the page."""
    service = queue(monitor)

    def add(count, start):
        with monitor.db.transaction() as session:
            for index in range(start, start + count):
                # No order id in the payload: each shown row looks its order up by key.
                session.add(
                    Job(
                        id=f"bare-{index:03d}",
                        key=f"provision:bare-{index:03d}",
                        kind="provision",
                        account_id=ACCOUNT,
                        payload={},
                        state="review",
                        available_at=second(timedelta(minutes=index)),
                    )
                )

    def statements():
        executed = []

        def record(conn, cursor, statement, parameters, context, executemany):
            executed.append(statement)

        event.listen(monitor.db.engine, "before_cursor_execute", record)
        try:
            page = service.list(OperationFilter(limit=5))
        finally:
            event.remove(monitor.db.engine, "before_cursor_execute", record)
        assert len(page.records) == 5
        return len(executed)

    add(10, 0)
    few = statements()
    add(60, 10)
    assert statements() == few


def test_filters_and_pages(monitor):
    every_kind(monitor)
    add_job(monitor.db, "job-old", timedelta(hours=3), state="failed")
    service = queue(monitor)
    jobs_only = service.list(OperationFilter(kinds=("job",)))
    assert [record.id for record in jobs_only.records] == ["job-1", "job-old"]
    assert jobs_only.counts["checkout"] == 1  # counts still show every kind
    failed = service.list(OperationFilter(states=("failed",)))
    assert [record.id for record in failed.records] == ["job-old"]
    assert failed.counts == {**dict.fromkeys(IDS, 0), "job": 1}
    recent = service.list(OperationFilter(since=second(timedelta(minutes=3, seconds=30))))
    assert [record.kind for record in recent.records] == ["job", "order", "payment_event"]
    first = service.list(OperationFilter(limit=4))
    rest = service.list(OperationFilter(limit=4, cursor=first.next_cursor))
    assert len(first.records) == 4 and rest.next_cursor is None
    assert [record.id for record in first.records + rest.records] == [
        record.id for record in service.list(OperationFilter()).records
    ]


def test_only_staff_see_and_close_the_queue(monitor):
    every_kind(monitor)
    token = queue(monitor).get("job", "job-1").record.token
    monitor.config.owner_id = None
    monitor.config.current_admin_ids = lambda: ()
    with pytest.raises(DomainError):
        queue(monitor).list(OperationFilter())
    with pytest.raises(DomainError):
        queue(monitor).resolve(Resolution(kind="job", id="job-1", token=token, actor=ACCOUNT))
    assert audits(monitor, "job-1") == []


def test_unknown_record_is_not_found(monitor):
    service = queue(monitor)
    assert service.get("job", "missing") is None and service.get("invoice", "x") is None
    with pytest.raises(DomainError) as error:
        service.resolve(Resolution(kind="job", id="missing", token="t", actor=ACCOUNT))
    assert error.value.status == 404


def test_resolved_job_alerts_again_only_when_it_comes_back(monitor, monkeypatch):
    add_job(monitor.db, "job-1")
    assert monitor.service.notify_owner() == 1
    resolve(queue(monitor), "job", "job-1")
    at(monkeypatch, now() + timedelta(hours=2))
    assert monitor.service.notify_owner() == 0
    change(monitor, "job", "job-1")
    assert monitor.service.notify_owner() == 1  # it came back: news for the owner again


# The owner alert links to the queue


def since_of(monitor, identifier):
    """The link's `since` for a job, from the stored time: no second boundary in between."""
    with monitor.db.transaction() as session:
        return since_param(session.get(Job, identifier).available_at)


def test_alert_links_to_the_new_records_above_the_list(monitor, monkeypatch):
    monitor.config.webhook_base_url = "https://shop.example.test/"
    add_job(monitor.db, "first", timedelta(minutes=20))
    add_job(monitor.db, "second", timedelta(minutes=5))
    first_since = since_of(monitor, "first")
    assert monitor.service.notify_owner() == 1
    [body] = alerts(monitor.db)
    link = f"https://shop.example.test/operations?since={first_since}"
    assert f"категориях.\n\nНовые записи в очереди: {link}\n\nПоследние записи:\n" in body
    assert body.split("Последние записи:\n")[1].startswith("Фоновая задача second · ")
    assert "—" not in body
    # The next alert starts from the record that is new to the owner, not from the oldest one.
    at(monkeypatch, now() + timedelta(hours=2))
    add_job(monitor.db, "third", timedelta(minutes=-110))
    assert monitor.service.notify_owner() == 1
    third_since = since_of(monitor, "third")
    assert f"/operations?since={third_since}\n" in alerts(monitor.db)[-1]


def test_alert_has_no_link_without_a_public_https_address(monitor):
    monitor.config.webhook_base_url = "http://shop.example.test"
    add_job(monitor.db, "first")
    assert monitor.service.notify_owner() == 1
    [body] = alerts(monitor.db)
    assert "/operations" not in body and "Последние записи:\n" in body


def test_resolved_delivery_and_new_kind_agree_with_existing_acknowledgement(monitor):
    """The page closes a delivery exactly like the existing «Решено»: same marker, same action."""
    add_delivery(monitor.db, monitor.config, "delivery-1", timedelta(minutes=5))
    resolve(queue(monitor), "delivery", "delivery-1")
    with monitor.db.transaction() as session:
        marker = session.get(Setting, "delivery-review:delivery-1")
        assert marker.value["actor_id"] == str(ACCOUNT)
    assert [audit.action for audit in audits(monitor, "delivery-1")] == [
        "notification_delivery_reviewed"
    ]
    with monitor.db.transaction() as session:
        assert session.get(NotificationDelivery, "delivery-1").state == "review"


# PostgreSQL: the review digests with real microsecond timestamps and NUMERIC amounts


@pytest.fixture
def postgres():
    configured = os.environ.get("SHOPBOT_TEST_POSTGRES_URL")
    if not configured:
        pytest.skip("Set SHOPBOT_TEST_POSTGRES_URL to a disposable shopbot_test_* database.")
    url = make_url(configured)
    if url.get_backend_name() != "postgresql" or not (url.database or "").startswith(
        "shopbot_test_"
    ):
        pytest.fail("Refusing to run outside a disposable shopbot_test_* database.")
    schema = "test_" + uuid4().hex
    root = create_engine(url, hide_parameters=True)
    with root.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    db = Database.__new__(Database)
    db.engine = create_engine(
        url.update_query_dict({"options": f"-csearch_path={schema}"}), hide_parameters=True
    )
    db.sessions = sessionmaker(db.engine, expire_on_commit=False)
    try:
        from sunrise_infrastructure.migrations import upgrade

        upgrade(db.engine)
        config = SimpleNamespace(
            test_telegram_recipients=str(TELEGRAM),
            email_allowlist=[],
            admin_telegram_allowlist=(),
            owner_id=str(TELEGRAM),
            current_admin_ids=lambda: (str(TELEGRAM),),
        )
        yield SimpleNamespace(db=db, config=config)
    finally:
        db.engine.dispose()
        with root.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        root.dispose()


def postgres_records(db, config):
    old = now() - timedelta(minutes=20, microseconds=123457)
    with db.transaction() as session:
        session.add(Account(id=ACCOUNT, telegram_id=TELEGRAM))
        session.flush()
        for order_id, status in (
            ("order-1", "reconciliation_required"),
            ("po-order", "awaiting_payment"),
            ("checkout-1", "awaiting_payment"),
        ):
            session.add(
                Quote(id="quote-" + order_id, account_id=ACCOUNT, snapshot={}, expires_at=now())
            )
            session.flush()
            session.add(
                Order(
                    id=order_id,
                    account_id=ACCOUNT,
                    quote_id="quote-" + order_id,
                    idempotency_key=uuid4().hex,
                    status=status,
                    amount="100.50",
                    currency="RUB",
                    created_at=old,
                )
            )
        session.flush()
        session.add(
            ProviderOperation(
                id="operation-1",
                order_id="po-order",
                terminal="main",
                state="outcome_unknown",
                request={"provider": "platega"},
            )
        )
        session.add(
            Checkout(
                id="checkout-1",
                provider="yookassa",
                context="shop",
                amount_minor=10050,
                currency="RUB",
                state="manual_review",
                review=True,
                created_at=old,
            )
        )
        session.add(
            Job(
                id="job-1",
                key="provision:job-1",
                kind="provision",
                account_id=ACCOUNT,
                payload={},
                state="review",
                attempts=1,
                available_at=old,
            )
        )
        session.add(
            Inbox(
                id="event-1",
                event_key="platega:event-1",
                payload={},
                state="review",
                created_at=old,
                available_at=old,
            )
        )
        notice = NotificationService(db, config).emit_in(
            session, ACCOUNT, "pg-delivery", "security", "Событие", "Текст", channel="email"
        )
        session.add(
            NotificationDelivery(
                id="delivery-1",
                notification_id=notice.id,
                channel="telegram",
                recipient="900000001",
                state="review",
                attempts=1,
                available_at=old,
                last_error="telegram_rejected",
            )
        )


def test_every_kind_resolves_and_comes_back_on_postgres(postgres):
    postgres_records(postgres.db, postgres.config)
    service = queue(postgres)
    assert service.list(OperationFilter()).counts == dict.fromkeys(IDS, 1)
    for kind, identifier in IDS.items():
        entry = resolve(service, kind, identifier, "Проверено на PostgreSQL.")
        assert (entry.kind, entry.actor) == (kind, str(ACCOUNT))
        closed = service.get(kind, identifier)
        assert closed.record.resolved is True and closed.journal == (entry,), kind
    page = service.list(OperationFilter())
    assert page.records == () and page.counts == dict.fromkeys(IDS, 0)
    assert len(page.recent) == 6
    # A microsecond-level change brings a record back.
    with postgres.db.transaction() as session:
        session.get(Job, "job-1").available_at += timedelta(microseconds=1)
        session.get(Inbox, "event-1").attempts += 1
        session.get(Order, "order-1").fulfilled_at = now()
    page = service.list(OperationFilter())
    assert sorted(record.id for record in page.records) == ["event-1", "job-1", "order-1"]
    assert all(record.can_resolve for record in page.records)


def test_two_concurrent_resolutions_write_one_entry_on_postgres(postgres):
    postgres_records(postgres.db, postgres.config)
    service = queue(postgres)
    token = service.get("job", "job-1").record.token
    barrier = threading.Barrier(2)

    def run(comment):
        barrier.wait()
        return service.resolve(
            Resolution(kind="job", id="job-1", token=token, actor=ACCOUNT, comment=comment)
        )

    with ThreadPoolExecutor(2) as pool:
        first, second_result = pool.map(run, ["Первый.", "Второй."])
    assert first == second_result
    with postgres.db.transaction() as session:
        assert (
            session.scalar(select(func.count()).select_from(Audit).where(Audit.target == "job-1"))
            == 1
        )


def test_audit_journal_indexes_on_postgres(postgres):
    with postgres.db.engine.connect() as connection:
        names = set(
            connection.scalars(
                text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE tablename = 'v5_audit' AND schemaname = current_schema()"
                )
            )
        )
    assert {"ix_v5_audit_action_created_at", "ix_v5_audit_action_target"} <= names
