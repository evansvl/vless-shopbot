"""Races of the store ports on separate database connections (plan 7.1, 7.2; spec 4.4).

Each racer runs in its own thread with its own event loop (`races.race`), so the two
transactions really overlap in Postgres.
"""

from __future__ import annotations

from sqlalchemy import func, select

from vless_shopbot_core.errors import Conflict
from vless_shopbot_core.models import Subscription, TgUser
from vless_shopbot_core.testing.contracts._support import customer, key, new_tg_id
from vless_shopbot_infrastructure.db import Account, Segment, Setting
from vless_shopbot_infrastructure.db import Subscription as SubscriptionRow

from .races import race


async def test_two_trial_requests_at_once_grant_one_trial(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    outcomes = await race(
        lambda: b.subscriptions.start_trial(s, c.id, key(s)),
        lambda: b.subscriptions.start_trial(s, c.id, key(s)),
    )
    granted = [o.value for o in outcomes if o.ok]
    refused = [o.error for o in outcomes if not o.ok]
    assert len(granted) == 1 and isinstance(granted[0], Subscription), outcomes
    assert len(refused) == 1 and isinstance(refused[0], Conflict), outcomes
    assert refused[0].code == "trial_used"
    with h.shop(s).db.transaction() as session:
        assert session.scalar(select(func.count()).select_from(SubscriptionRow)) == 1
        assert session.scalar(select(func.count()).select_from(Segment)) == 1


async def test_one_update_delivered_twice_at_once_grants_one_trial(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    request_key = key(s)
    outcomes = await race(
        lambda: b.subscriptions.start_trial(s, c.id, request_key),
        lambda: b.subscriptions.start_trial(s, c.id, request_key),
    )
    first, second = (o.unwrap() for o in outcomes)
    assert first.id == second.id and first.expires_at == second.expires_at
    with h.shop(s).db.transaction() as session:
        assert session.scalar(select(func.count()).select_from(Segment)) == 1
        markers = select(func.count()).select_from(Setting).where(Setting.key.like("idem:%"))
        assert session.scalar(markers) == 1


async def test_two_first_updates_of_one_person_create_one_customer(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    user = TgUser(id=new_tg_id(), username="example_user", first_name="Example")
    outcomes = await race(
        lambda: b.customers.touch(s, user, None),
        lambda: b.customers.touch(s, user, None),
    )
    first, second = (o.unwrap() for o in outcomes)
    assert first.id == second.id and first.started_at == second.started_at
    with h.shop(s).db.transaction() as session:
        count = select(func.count()).select_from(Account).where(Account.telegram_id == user.id)
        assert session.scalar(count) == 1
