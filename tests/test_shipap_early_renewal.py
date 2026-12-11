"""Early renewal extends the panel term at once (ported from shipap f5d6a2a).

Upstream test_panel_entitlement_freshness.py runs this on PostgreSQL after a real checkout.
Here the same Commerce._provision_payload reads segments written directly to SQLite.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, select

from vless_shopbot_infrastructure.commerce import Commerce
from vless_shopbot_infrastructure.db import (
    Account,
    Base,
    Database,
    Job,
    Payment,
    Product,
    RefundReview,
    Segment,
    Setting,
    Subscription,
    now,
)

BASIS = {"currency": "RUB", "period_days": 30, "products": {"plan": "37.00"}}


def _as_utc(target, *_):
    for attribute in target.__mapper__.column_attrs:
        value = target.__dict__.get(attribute.key)
        if isinstance(value, datetime) and value.tzinfo is None:
            target.__dict__[attribute.key] = value.replace(tzinfo=UTC)


@pytest.fixture
def entitlement(tmp_path):
    db = Database("sqlite:///" + str(tmp_path / "renewal.db"))
    event.listen(Base, "load", _as_utc, propagate=True)
    event.listen(Base, "refresh", _as_utc, propagate=True)
    Base.metadata.create_all(db.engine)
    expiry = now() + timedelta(days=5)
    with db.transaction() as session:
        session.add(Account(id=1, telegram_id=456))
        session.add(
            Product(
                id="plan",
                code="plan",
                name="Тариф",
                tier_level=1,
                price=Decimal("37.00"),
                currency="RUB",
                included_devices=4,
            )
        )
        session.flush()
        session.add(
            Subscription(
                id="sub", account_id=1, product_id="plan", status="active", expires_at=expiry
            )
        )
        session.flush()
        current = Segment(
            subscription_id="sub",
            product_id="plan",
            starts_at=expiry - timedelta(days=30),
            ends_at=expiry,
            devices=4,
            paid_value=Decimal("37.00"),
            price_basis=BASIS,
        )
        session.add(current)
        session.flush()
        segment_id = current.id
    try:
        yield db, Commerce(db, local_test=True), segment_id, expiry
    finally:
        event.remove(Base, "load", _as_utc)
        event.remove(Base, "refresh", _as_utc)
        db.engine.dispose()


@pytest.mark.parametrize("case", ["contiguous", "chain", "gap", "refunded"])
def test_early_renewal_extends_panel_target_through_contiguous_paid_time_only(entitlement, case):
    # contiguous and chain fail on old code; gap and refunded are regression guards.
    db, commerce, segment_id, expiry = entitlement
    # Real renewals start a fraction of a millisecond after the current end.
    starts = expiry + (timedelta(days=1) if case == "gap" else timedelta(microseconds=530))
    with db.transaction() as session:
        session.add(
            Segment(
                subscription_id="sub",
                product_id="plan",
                starts_at=starts,
                ends_at=starts + timedelta(days=30),
                devices=4,
                paid_value=Decimal("37.00"),
                price_basis=BASIS,
                kind="refunded" if case == "refunded" else "paid",
            )
        )
        if case == "chain":
            session.add(
                Segment(
                    subscription_id="sub",
                    product_id="plan",
                    starts_at=starts + timedelta(days=30),
                    ends_at=starts + timedelta(days=37),
                    devices=4,
                    paid_value=Decimal("0.00"),
                    price_basis=BASIS,
                    kind="promo_gift",
                )
            )
    expected = {
        "contiguous": starts + timedelta(days=30),
        "chain": starts + timedelta(days=37),
    }.get(case, expiry)
    with db.transaction() as session:
        target = commerce._provision_payload(session, session.get(Subscription, "sub"))
        assert target["active_segment_id"] == segment_id
        assert datetime.fromisoformat(target["expires_at"]) == expected
        assert target["panel_status"] == "ACTIVE"


def test_refund_of_the_renewal_shrinks_the_target_back(entitlement):
    # A refund turns the renewal segment into kind "refunded": the term returns to the paid end.
    db, commerce, _, expiry = entitlement
    starts = expiry + timedelta(microseconds=530)
    with db.transaction() as session:
        renewal = Segment(
            subscription_id="sub",
            product_id="plan",
            starts_at=starts,
            ends_at=starts + timedelta(days=30),
            devices=4,
            paid_value=Decimal("37.00"),
            price_basis=BASIS,
        )
        session.add(renewal)
        session.flush()
        renewal_id = renewal.id
    with db.transaction() as session:
        target = commerce._provision_payload(session, session.get(Subscription, "sub"))
        assert datetime.fromisoformat(target["expires_at"]) == starts + timedelta(days=30)
        session.get(Segment, renewal_id).kind = "refunded"
    with db.transaction() as session:
        target = commerce._provision_payload(session, session.get(Subscription, "sub"))
        assert datetime.fromisoformat(target["expires_at"]) == expiry


# End to end: real checkout, fulfilment, refund review and segment boundary on SQLite.


@pytest.fixture
def shop(tmp_path, monkeypatch):
    from shop_bot.port.commerce import WebsiteLegal

    db = Database("sqlite:///" + str(tmp_path / "shop.db"))

    @event.listens_for(db.engine, "connect")
    def postgres_functions(connection, _):
        connection.create_function("pg_advisory_xact_lock", 1, lambda key: None)
        connection.create_function("hashtextextended", 2, lambda value, seed: 0)

    event.listen(Base, "load", _as_utc, propagate=True)
    event.listen(Base, "refresh", _as_utc, propagate=True)
    Base.metadata.create_all(db.engine)
    with db.transaction() as session:
        session.add(Account(id=1, telegram_id=456))
        session.add(
            Product(
                id="plan",
                code="plan",
                name="Тариф",
                tier_level=1,
                price=Decimal("100.00"),
                currency="RUB",
                included_devices=1,
                presentation={"periods": [{"days": 30, "months": 1, "discount_percent": "0"}]},
            )
        )
        session.add(Setting(key="discounts", value={"cap": "100", "bonus_cap": "100"}))
    # The application's Commerce accepts purchases while no legal documents are configured.
    monkeypatch.setattr(Commerce, "legal", property(lambda self: WebsiteLegal(self)))
    commerce = Commerce(db, local_test=True)
    try:
        yield db, commerce
    finally:
        event.remove(Base, "load", _as_utc)
        event.remove(Base, "refresh", _as_utc)
        db.engine.dispose()


def pay(commerce, action, key, subscription_id=None):
    quote = commerce.quote(1, "plan", 30, action, subscription_id=subscription_id)
    order = commerce.create_order(1, quote["id"], key)
    assert commerce.test_pay(1, order["id"])["status"] == "paid"
    return order["id"]


def provision_target(db, key):
    with db.transaction() as session:
        payload = session.scalar(select(Job).where(Job.key == key)).payload
    return datetime.fromisoformat(payload["expires_at"]), payload


def renewed(shop):
    db, commerce = shop
    first = pay(commerce, "purchase", "first")
    with db.transaction() as session:
        sid = session.scalar(select(Subscription.id))
        paid_end = session.get(Subscription, sid).expires_at
    renewal = pay(commerce, "renew", "renewal", subscription_id=sid)
    return sid, first, renewal, paid_end


def test_paid_early_renewal_provisions_the_whole_paid_term_at_once(shop):
    db, _ = shop
    sid, first, renewal, paid_end = renewed(shop)
    assert provision_target(db, "provision:" + first)[0] == paid_end
    target, payload = provision_target(db, "provision:" + renewal)
    # Old code kept the panel at the first period's end until the boundary.
    assert target == paid_end + timedelta(days=30)
    assert (payload["panel_status"], payload["desired_subscription_status"]) == ("ACTIVE", "active")


def test_refund_of_an_early_renewal_shrinks_the_panel_term_back(shop):
    from vless_shopbot_infrastructure.billing import Billing
    from vless_shopbot_infrastructure.refund_reviews import RefundReviews

    db, commerce = shop
    sid, _, renewal, paid_end = renewed(shop)
    assert provision_target(db, "provision:" + renewal)[0] == paid_end + timedelta(days=30)
    with db.transaction() as session:
        payment = session.scalar(select(Payment).where(Payment.order_id == renewal))
        # Stand-in for a gateway payment: local test payments have no gateway identity.
        payment.provider, payment.terminal = "platega", "merchant"
        provider_id = payment.provider_id
    result = Billing(commerce, "merchant", "local_test", provider="platega").refund(
        provider_id, "refund-1", Decimal("100.00"), now()
    )
    # A future period has no usage yet, so billing always routes it to an owner decision.
    assert result["entitlement_action"] == "manual_review"
    with db.transaction() as session:
        review = session.scalar(select(RefundReview))
        version = session.get(Subscription, sid).version
    RefundReviews(commerce).resolve(
        1, review.id, "revoke", "Возврат оплаты продления", expected_subscription_version=version
    )
    target, payload = provision_target(db, "refund-review:" + review.id)
    assert target == paid_end
    assert payload["panel_status"] == "ACTIVE"


def test_boundary_after_early_renewal_neither_extends_again_nor_expires(shop):
    db, commerce = shop
    sid, _, renewal, paid_end = renewed(shop)
    target, _ = provision_target(db, "provision:" + renewal)
    # Move the paid history back so the first period ended a minute ago.
    shift = paid_end - now() + timedelta(minutes=1)
    with db.transaction() as session:
        for segment in session.scalars(select(Segment).where(Segment.subscription_id == sid)):
            segment.starts_at -= shift
            segment.ends_at -= shift
        session.get(Subscription, sid).expires_at -= shift
    commerce.apply_segment_boundaries()
    with db.transaction() as session:
        boundary = [
            job.payload for job in session.scalars(select(Job).where(Job.key.like("segment:%")))
        ]
    assert len(boundary) == 1
    assert datetime.fromisoformat(boundary[0]["expires_at"]) == target - shift
    assert (boundary[0]["panel_status"], boundary[0]["desired_subscription_status"]) == (
        "ACTIVE",
        "active",
    )
    commerce.apply_segment_boundaries()
    with db.transaction() as session:
        assert len(list(session.scalars(select(Job).where(Job.key.like("segment:%"))))) == 1
