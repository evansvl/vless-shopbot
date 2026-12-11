"""Optional real-PostgreSQL tests; only explicitly named disposable databases are accepted."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from helpers import migration_head
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from vless_shopbot_infrastructure.db import (
    Account,
    Audit,
    Base,
    Database,
    Notification,
    NotificationDelivery,
    Order,
    Payment,
    Product,
    Quote,
    Setting,
    Subscription,
    now,
)
from vless_shopbot_infrastructure.migrations import upgrade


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


def previous_schema(engine, target="v11_0019"):
    config = Config()
    import vless_shopbot_infrastructure.migrations as migrations

    config.set_main_option("script_location", str(Path(migrations.__file__).parent))
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, target)


def seed_account(session, account_id):
    """An account in an older schema, without the columns later revisions add to the model."""
    session.execute(
        text(
            "INSERT INTO v5_accounts (id, telegram_id, email_verified,"
            " telegram_notifications_blocked, unlink_warnings, unlink_warnings_total,"
            " unlink_blocked, credit_balance, credit_reserved, credit_provenance, bonus_balance,"
            " bonus_reserved, created_at, legacy_consent)"
            " VALUES (:id, :id, false, false, 0, 0, false, 0, 0, 'unverified', 0, 0, now(), '{}')"
        ),
        {"id": account_id},
    )


def seed_subscription(session, subscription_id, account_id):
    """A subscription in an older schema, without the columns later revisions add (shop_0027)."""
    session.execute(
        text(
            "INSERT INTO v5_subscriptions (id, account_id, name, status, version, environment)"
            " VALUES (:id, :account, 'Моя подписка', 'provisioning_pending', 1, 'local_test')"
        ),
        {"id": subscription_id, "account": account_id},
    )


def test_empty_database_upgrade_is_repeatable_and_matches_models(postgres):
    upgrade(postgres)
    upgrade(postgres)
    tables = inspect(postgres)
    assert set(Base.metadata.tables).issubset(tables.get_table_names())
    for name, table in Base.metadata.tables.items():
        assert {column.name for column in table.columns} == {
            column["name"] for column in tables.get_columns(name)
        }, name
    assert any(
        item["name"] == "uq_v5_subscriptions_account_seq"
        and item["column_names"] == ["account_id", "seq"]
        for item in tables.get_unique_constraints("v5_subscriptions")
    )


def test_previous_schema_upgrade_preserves_subscription(postgres):
    previous_schema(postgres)
    with Session(postgres) as session, session.begin():
        seed_account(session, 1001)
        seed_subscription(session, "preserved", 1001)
    upgrade(postgres)
    with Session(postgres) as session:
        assert session.get(Subscription, "preserved").account_id == 1001
    with postgres.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM v5_alembic_version"))
            == migration_head()
        )


def test_inbox_cleanup_preserves_outbound_events_and_removes_ephemeral_news(postgres):
    previous_schema(postgres, "shop_0021")
    with Session(postgres) as session, session.begin():
        seed_account(session, 1001)
        session.add(
            Notification(
                id="preserved-notice",
                account_id=1001,
                event_key="device:preserved",
                kind="device_unlink",
                title="Устройство отключено",
                audience="account",
                body="Событие остается в очереди отправки.",
            )
        )
        session.flush()
        session.add(
            NotificationDelivery(
                id="preserved-delivery",
                notification_id="preserved-notice",
                channel="telegram",
                recipient="1001",
            )
        )
        session.add(
            NotificationDelivery(
                id="cancelled-push-delivery",
                notification_id="preserved-notice",
                channel="push",
                recipient="old-browser",
            )
        )
        session.add(Setting(key="node_news:" + "a" * 64, value={"state": "outage"}))
        session.execute(
            text(
                "INSERT INTO v11_notification_preferences (account_id,browser_enabled) "
                "VALUES (1001,true)"
            )
        )
        session.execute(
            text(
                "INSERT INTO v11_push_subscriptions "
                "(id,account_id,endpoint_digest,subscription_ciphertext,created_at) "
                "VALUES ('old-browser',1001,:digest,'discarded-test-data',:created_at)"
            ),
            {"digest": "a" * 64, "created_at": now()},
        )
    upgrade(postgres)
    with Session(postgres) as session:
        notification = session.get(Notification, "preserved-notice")
        delivery = session.get(NotificationDelivery, "preserved-delivery")
        push_delivery = session.get(NotificationDelivery, "cancelled-push-delivery")
        assert notification.body == "Событие остается в очереди отправки."
        assert delivery.state == "pending" and delivery.recipient == "1001"
        assert (
            push_delivery.state == "cancelled"
            and push_delivery.last_error == "browser_push_removed"
        )
    with postgres.connect() as connection:
        assert "read_at" not in {
            column["name"] for column in inspect(postgres).get_columns("v11_notifications")
        }
        assert (
            connection.scalar(text("SELECT count(*) FROM v5_settings WHERE key LIKE 'node_news:%'"))
            == 0
        )
    assert not {"v11_notification_preferences", "v11_push_subscriptions"} & set(
        inspect(postgres).get_table_names()
    )


@pytest.mark.parametrize("status", ["awaiting_payment", "paid"])
@pytest.mark.parametrize("previous", ["v11_0019", "shop_0020"])
def test_previous_payment_history_survives_upgrade(postgres, status, previous):
    previous_schema(postgres, previous)
    with Session(postgres) as session, session.begin():
        seed_account(session, 1001)
        session.add(
            Quote(
                id="snapshot",
                account_id=1001,
                snapshot={"total": "199.00", "currency": "RUB"},
                expires_at=now() + timedelta(hours=1),
            )
        )
        session.flush()
        # Without the order columns of shop_0025, which the older schema does not have.
        session.execute(
            text(
                "INSERT INTO v5_orders (id, account_id, quote_id, idempotency_key, status, amount,"
                " currency, source, environment, created_at, fulfilled_at) VALUES ('history',"
                " 1001, 'snapshot', 'click', :status, 199.00, 'RUB', 'site', 'sandbox', now(),"
                " :fulfilled)"
            ),
            {"status": status, "fulfilled": now() if status == "paid" else None},
        )
        if status == "paid":
            session.add(
                Payment(
                    id="payment",
                    provider="heleket",
                    provider_id="external-invoice",
                    order_id="history",
                    account_id=1001,
                    amount=Decimal("199.00"),
                    currency="RUB",
                    environment="sandbox",
                )
            )
    upgrade(postgres)
    with Session(postgres) as session:
        order = session.get(Order, "history")
        assert order.status == status and order.amount == Decimal("199.00")
        assert session.get(Quote, "snapshot").snapshot == {"total": "199.00", "currency": "RUB"}
        payment = session.get(Payment, "payment")
        assert (payment is not None) == (status == "paid")
        if payment:
            assert payment.provider_id == "external-invoice" and order.fulfilled_at is not None


def test_duplicate_legacy_rows_abort_upgrade_without_deleting_anything(postgres):
    previous_schema(postgres)
    with Session(postgres) as session, session.begin():
        seed_account(session, 1001)
        for value in ("first", "second"):
            seed_subscription(session, value, 1001)
    with pytest.raises(RuntimeError, match="no rows were deleted"):
        upgrade(postgres)
    with Session(postgres) as session:
        assert session.scalar(text("SELECT count(*) FROM v5_subscriptions")) == 2
    with postgres.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM v5_alembic_version")) == "v11_0019"


def test_concurrent_subscription_inserts_cannot_break_single_subscription_rule(postgres):
    upgrade(postgres)
    with Session(postgres) as session, session.begin():
        session.add(Account(id=1001, telegram_id=1001))
    barrier = Barrier(2)

    def create(identifier):
        try:
            with Session(postgres) as session, session.begin():
                barrier.wait(timeout=10)
                session.add(Subscription(id=identifier, account_id=1001))
            return "created"
        except IntegrityError:
            return "duplicate"

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(create, ("first", "second")))
    assert sorted(results) == ["created", "duplicate"]
    with Session(postgres) as session:
        assert len(list(session.scalars(select(Subscription)))) == 1


def test_shop_0025_upgrades_to_the_withdrawal_decision_key(postgres):
    def columns():
        return {
            column["name"] for column in inspect(postgres).get_columns("v5_withdrawal_requests")
        }

    previous_schema(postgres, "shop_0025")
    assert "decided_key" not in columns()
    upgrade(postgres)
    assert "decided_key" in columns()
    upgrade(postgres)
    with postgres.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM v5_alembic_version"))
            == migration_head()
        )


def test_concurrent_upgrade_attempts_serialize(postgres):
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _: upgrade(postgres), range(2)))
    with postgres.connect() as connection:
        assert (
            connection.scalar(text("SELECT version_num FROM v5_alembic_version"))
            == migration_head()
        )


def test_account_merge_with_two_subscriptions_is_rejected_before_mutation(postgres):
    from vless_shopbot_core.errors import DomainError
    from vless_shopbot_infrastructure.accounts import Accounts
    from vless_shopbot_infrastructure.db import MergeProof
    from vless_shopbot_infrastructure.security import digest

    upgrade(postgres)
    db = Database(postgres.url)
    try:
        with db.transaction() as session:
            session.add_all(
                [Account(id=1001, email="test@example.test"), Account(id=1002, telegram_id=1002)]
            )
            session.flush()
            session.add_all(
                [
                    Subscription(id="first", account_id=1001),
                    Subscription(id="second", account_id=1002),
                ]
            )
            session.add(
                MergeProof(
                    id="proof",
                    source_id=1001,
                    target_id=1002,
                    secret_hash=digest("test-secret"),
                    expires_at=now() + timedelta(minutes=5),
                )
            )
        service = Accounts(db, None, SimpleNamespace())
        with pytest.raises(DomainError) as exc:
            service.confirm_telegram_link(1002, "proof.test-secret")
        assert exc.value.code == "subscription_merge_review"
        with db.transaction() as session:
            assert session.get(Subscription, "first").account_id == 1001
            assert session.get(Subscription, "second").account_id == 1002
            assert session.get(Account, 1002).telegram_id == 1002
            assert session.get(MergeProof, "proof").used is False
    finally:
        db.engine.dispose()


def test_existing_subscription_rejects_another_purchase_quote(postgres):
    from vless_shopbot_core.errors import DomainError
    from vless_shopbot_infrastructure.commerce import Commerce

    upgrade(postgres)
    db = Database(postgres.url)
    try:
        with db.transaction() as session:
            session.add(Account(id=1001, telegram_id=1001))
            session.add(
                Product(
                    id="plan",
                    code="plan",
                    name="Тариф",
                    tier_level=1,
                    price=Decimal("199.00"),
                    currency="RUB",
                    included_devices=1,
                    presentation={"periods": [{"days": 30, "months": 1, "discount_percent": "0"}]},
                )
            )
            session.flush()
            session.add(Subscription(id="existing", account_id=1001, product_id="plan"))
        with pytest.raises(DomainError) as exc:
            Commerce(db, local_test=True).quote(1001, "plan", 30, "purchase")
        assert exc.value.code == "subscription_exists"
        with db.transaction() as session:
            assert not list(session.scalars(select(Quote)))
    finally:
        db.engine.dispose()


@pytest.mark.parametrize("provider", ["platega", "cryptobot", "heleket"])
def test_second_first_purchase_payment_is_retained_for_review_and_replay_is_safe(
    postgres, provider
):
    from vless_shopbot_infrastructure.billing import Billing, VerifiedPayment
    from vless_shopbot_infrastructure.commerce import Commerce

    upgrade(postgres)
    db = Database(postgres.url)
    try:
        with db.transaction() as session:
            session.add(Account(id=1001, telegram_id=1001))
            session.flush()
            session.add(Subscription(id="existing", account_id=1001))
            session.add(
                Quote(
                    id="old-quote",
                    account_id=1001,
                    snapshot={},
                    expires_at=now() + timedelta(hours=1),
                )
            )
            session.flush()
            session.add(
                Order(
                    id="second-first-purchase",
                    account_id=1001,
                    quote_id="old-quote",
                    idempotency_key="old-click",
                    amount=Decimal("199.00"),
                    currency="RUB",
                    environment="sandbox",
                )
            )
        fact = VerifiedPayment(
            provider,
            "external-id",
            "test-terminal",
            "sandbox",
            "second-first-purchase",
            Decimal("199.00"),
            "RUB",
            now(),
        )
        for _ in range(3):
            billing = Billing(Commerce(db, local_test=True), "test-terminal", "sandbox")
            assert billing.accept(fact)["status"] == "reconciliation_required"
        with db.transaction() as session:
            assert len(list(session.scalars(select(Payment)))) == 1
            assert len(list(session.scalars(select(Subscription)))) == 1
            assert session.get(Order, fact.order_id).fulfilled_at is None
            assert (
                len(
                    list(
                        session.scalars(
                            select(Audit).where(Audit.action == "duplicate_subscription_payment")
                        )
                    )
                )
                == 1
            )
    finally:
        db.engine.dispose()


def test_native_settlement_external_ids_are_scoped_to_provider(postgres):
    from vless_shopbot_core.errors import DomainError
    from vless_shopbot_infrastructure.billing import Billing
    from vless_shopbot_infrastructure.commerce import Commerce

    upgrade(postgres)
    db = Database(postgres.url)
    try:
        with db.transaction() as session:
            session.add(Account(id=1001, telegram_id=1001))
            session.flush()
            for provider in ("platega", "cryptobot", "heleket"):
                session.add(
                    Quote(id="quote-" + provider, account_id=1001, snapshot={}, expires_at=now())
                )
            session.flush()
            for provider in ("platega", "cryptobot", "heleket"):
                session.add(
                    Order(
                        id=provider,
                        account_id=1001,
                        quote_id="quote-" + provider,
                        idempotency_key=provider,
                        amount=Decimal("199"),
                        currency="RUB",
                        environment="sandbox",
                    )
                )
            session.flush()
            for provider in ("platega", "cryptobot", "heleket"):
                session.add(
                    Payment(
                        id=provider,
                        provider=provider,
                        provider_id="shared-external-id",
                        terminal="merchant",
                        environment="sandbox",
                        order_id=provider,
                        account_id=1001,
                        amount=Decimal("199"),
                        currency="RUB",
                        paid_at=now(),
                    )
                )
        billing = Billing(Commerce(db, local_test=True), "merchant", "sandbox", provider="platega")
        instant = now()
        for _ in range(2):
            assert billing.record_settlement(
                "shared-external-id", "settlement", Decimal("1"), "RUB", None, instant
            ) == {"status": "recorded"}
        with db.transaction() as session:
            assert session.get(Payment, "platega").fee == Decimal("1")
            assert session.get(Payment, "cryptobot").fee is None
            assert session.get(Payment, "heleket").fee is None
        with pytest.raises(DomainError) as error:
            billing.refund("unknown-id", "refund", Decimal("1"), instant)
        assert error.value.code == "not_found"
    finally:
        db.engine.dispose()
