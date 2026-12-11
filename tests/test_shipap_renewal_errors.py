"""Panel facts name the reason renewal pricing is blocked (ported from shipap 4085a2b).

Upstream checks ``renewal_pricing_error`` against PostgreSQL and a fake Remnawave panel. Here
``panel_entitlements.facts`` reads a panel observation written directly to SQLite.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event

from vless_shopbot_infrastructure import panel_entitlements
from vless_shopbot_infrastructure.commerce import Commerce
from vless_shopbot_infrastructure.db import (
    Account,
    Base,
    Database,
    Job,
    PanelObservation,
    Product,
    Setting,
    Subscription,
    now,
)

SQUAD = "11111111-1111-4111-8111-111111111111"


def _as_utc(target, *_):
    for attribute in target.__mapper__.column_attrs:
        value = target.__dict__.get(attribute.key)
        if isinstance(value, datetime) and value.tzinfo is None:
            target.__dict__[attribute.key] = value.replace(tzinfo=UTC)


@pytest.fixture
def db(tmp_path):
    database = Database("sqlite:///" + str(tmp_path / "renewal-errors.db"))

    @event.listens_for(database.engine, "connect")
    def postgres_functions(connection, _):
        # The dashboard bonus balance uses PostgreSQL split_part.
        connection.create_function(
            "split_part", 3, lambda value, sep, n: (value.split(sep) + [""] * n)[n - 1]
        )

    event.listen(Base, "load", _as_utc, propagate=True)
    event.listen(Base, "refresh", _as_utc, propagate=True)
    Base.metadata.create_all(database.engine)
    expiry = now() + timedelta(days=5)
    with database.transaction() as session:
        session.add(Account(id=1, telegram_id=456))
        session.add(
            Product(
                id="plan",
                code="plan",
                name="Тариф",
                tier_level=1,
                price=Decimal("99.00"),
                currency="RUB",
                included_devices=4,
                internal_squad_uuid=SQUAD,
            )
        )
        session.flush()
        session.add(
            Subscription(
                id="sub",
                account_id=1,
                product_id="plan",
                status="active",
                expires_at=expiry,
                devices_limit=4,
                panel_user_id=1,
                short_uuid="short-1",
                environment="local_test",
            )
        )
        session.add(
            Setting(
                key="panel_test:sub",
                value={
                    "subscription_id": "sub",
                    "environment": "local_test",
                    "account_id": "1",
                    "binding": {"short_uuid": "short-1", "user_id": "1"},
                },
            )
        )
        session.flush()
        session.add(
            PanelObservation(
                subscription_id="sub",
                kind="user",
                resource_id="1",
                status="ACTIVE",
                observed_at=now(),
                payload={
                    "source": "remnawave",
                    "binding": {"short_uuid": "short-1", "user_id": "1"},
                    "environment": "local_test",
                    "account_id": "1",
                    "subscription_version": 1,
                    "expires_at": expiry.isoformat(),
                    "devices_limit": 4,
                    "internal_squad_uuids": [SQUAD],
                    "panel_product_id": "plan",
                },
            )
        )
    try:
        yield database
    finally:
        event.remove(Base, "load", _as_utc)
        event.remove(Base, "refresh", _as_utc)
        database.engine.dispose()


def change(db, *, status=None, observed_at=None, **payload):
    with db.transaction() as session:
        record = session.query(PanelObservation).filter_by(subscription_id="sub").one()
        record.status = status or record.status
        record.observed_at = observed_at or record.observed_at
        record.payload = {**record.payload, **payload}


def facts(db):
    with db.transaction() as session:
        return panel_entitlements.facts(session, session.get(Subscription, "sub"))


def test_fresh_priced_panel_has_no_renewal_error(db):
    value = facts(db)
    assert value["renewal_pricing_state"] == "ready"
    assert value["renewal_pricing_error"] is None


def test_stale_panel_data_needs_a_sync(db):
    change(db, observed_at=now() - timedelta(hours=1))
    value = facts(db)
    assert value["panel_sync_state"] == "stale"
    assert value["renewal_pricing_state"] == "blocked"
    assert value["renewal_pricing_error"] == "panel_sync_required"


def test_unfinished_panel_job_is_reported_as_a_pending_sync(db):
    with db.transaction() as session:
        session.add(
            Job(
                key="provision:sub:1",
                kind="provision",
                state="pending",
                payload={"subscription_id": "sub", "version": 1},
            )
        )
    value = facts(db)
    assert value["panel_sync_state"] == "pending"
    assert value["renewal_pricing_error"] == "panel_sync_required"


@pytest.mark.parametrize("status", ["DISABLED", "LIMITED"])
def test_panel_restriction_names_restricted_access(db, status):
    change(db, status=status)
    value = facts(db)
    assert value["renewal_pricing_state"] == "blocked"
    assert value["renewal_pricing_error"] == "panel_access_restricted"


def test_unmatched_panel_squads_name_an_unverified_tariff(db):
    change(db, internal_squad_uuids=["22222222-2222-4222-8222-222222222222"])
    value = facts(db)
    assert value["renewal_pricing_state"] == "blocked"
    assert value["renewal_pricing_error"] == "panel_product_unverified"


def test_retired_tariff_on_the_panel_is_its_own_reason(db):
    # Our deviation from upstream: a tariff that is no longer sold gets its own reason.
    with db.transaction() as session:
        session.get(Product, "plan").available = False
    value = facts(db)
    assert value["renewal_pricing_state"] == "blocked"
    assert value["renewal_pricing_error"] == "panel_product_unavailable"


@pytest.mark.parametrize("limit", [None, 0, 101])
def test_unpriceable_panel_device_limit_names_the_device_limit(db, limit):
    change(db, devices_limit=limit)
    value = facts(db)
    assert value["renewal_pricing_state"] == "blocked"
    assert value["renewal_pricing_error"] == "panel_capacity_unpriced"


def test_sync_problem_is_named_before_any_other_reason(db):
    change(
        db,
        status="DISABLED",
        observed_at=now() - timedelta(hours=1),
        devices_limit=None,
        internal_squad_uuids=[],
    )
    assert facts(db)["renewal_pricing_error"] == "panel_sync_required"


def test_subscription_without_panel_binding_has_no_renewal_error(db):
    with db.transaction() as session:
        session.get(Subscription, "sub").panel_user_id = None
    value = facts(db)
    assert value["renewal_pricing_state"] == "ready"
    assert value["renewal_pricing_error"] is None


def test_dashboard_hands_the_reason_to_the_bot(db):
    change(db, devices_limit=None)
    sub = Commerce(db, local_test=True).dashboard(1)["subscriptions"][0]
    assert sub["renewal_pricing_state"] == "blocked"
    assert sub["renewal_pricing_error"] == "panel_capacity_unpriced"
