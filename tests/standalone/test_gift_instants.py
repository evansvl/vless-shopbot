"""Owner gifts and free-day promo codes on a Postgres session in another time zone (engine).

`verified_owner_gift_in` and `verified_gift_claim_in` checked the stored expiry against
`segment.ends_at.isoformat()`. A session time zone other than UTC renders the same instant as
`+04:00`, so the check failed closed and the panel was never asked: a trial or free days on
such an installation stayed without a VPN subscription. They compare instants now
(`gifts.same_instant`); a missing, unparsable or naive value still fails.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from vless_shopbot_core.models import Promo
from vless_shopbot_core.testing.contracts._support import customer, key
from vless_shopbot_infrastructure.gifts import same_instant

from .test_store_new_link import _instant, _production_shop, _row

pytestmark = pytest.mark.money

MOMENT = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "stored, expected",
    [
        (MOMENT.isoformat(), True),
        (MOMENT.astimezone(timezone(timedelta(hours=4))).isoformat(), True),
        ("2026-12-11T10:00:00Z", True),
        ((MOMENT + timedelta(seconds=1)).isoformat(), False),
        ("2026-12-11T10:00:00", False),  # naive
        ("not a date", False),
        ("", False),
        (None, False),
        (1765447200, False),
    ],
)
def test_same_instant_compares_moments_and_fails_closed(stored, expected):
    assert same_instant(stored, MOMENT) is expected


def test_same_instant_refuses_a_naive_moment():
    assert same_instant(MOMENT.isoformat(), MOMENT.replace(tzinfo=None)) is False


def _session_time_zone(shop, zone="Asia/Tbilisi"):
    """Every new connection of this shop's engine uses `zone`, as a server or PGTZ would."""
    engine = shop.db.engine

    @event.listens_for(engine, "connect")
    def set_zone(connection, _):
        with connection.cursor() as cursor:
            cursor.execute(f"SET TIME ZONE '{zone}'")
        connection.commit()

    engine.dispose()
    with shop.db.transaction() as session:
        assert session.connection().exec_driver_sql("SHOW TIME ZONE").scalar() == zone


async def test_a_trial_reaches_the_panel_in_another_session_time_zone(standalone_harness):
    h = standalone_harness
    s, shop, panel, commerce = await _production_shop(h)
    _session_time_zone(shop)
    c = await customer(h, s)
    trial = await h.backends(s).subscriptions.start_trial(s, c.id, key(s))
    commerce.provisioning.run_jobs()
    _, jobs = _row(shop, trial.id)
    assert jobs["provision"][0] == "done", jobs
    (user,) = panel.users.values()
    assert _instant(user["expireAt"]) == trial.expires_at


async def test_free_days_without_a_subscription_reach_the_panel_in_another_session_time_zone(
    standalone_harness,
):
    """A free-days code that creates the subscription: its gift terms hold the clock's UTC
    instants, the check reads them back from the database in the session's zone."""
    h = standalone_harness
    s, shop, panel, commerce = await _production_shop(h)
    _session_time_zone(shop)
    b = h.backends(s)
    c = await customer(h, s)
    await h.add_promo(
        s, Promo(code="EXAMPLE7", reward_type="free_days", reward_days=7, tariff_id="base")
    )
    assert b.promos is not None
    created = await b.promos.apply_days(s, c.id, "EXAMPLE7", None, key(s))
    commerce.provisioning.run_jobs()
    _, jobs = _row(shop, created.id)
    assert jobs["provision"][0] == "done", jobs
    (user,) = panel.users.values()
    assert _instant(user["expireAt"]) == created.expires_at
