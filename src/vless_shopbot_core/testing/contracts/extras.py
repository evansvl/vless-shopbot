"""Contracts of SubscriptionExtrasSource, the optional port of the subscription card (row 3.3)."""

from __future__ import annotations

from ...errors import NotFound
from ...models import SubscriptionExtras
from ._support import NotApplicable, contract, customer, key, raises
from .harness import Harness


@contract("SubscriptionExtrasSource")
async def extras_of_a_new_subscription_belong_to_its_customer(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    if b.extras is None:
        raise NotApplicable("the backend keeps no subscription extras")
    c, other = await customer(h, s), await customer(h, s)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))
    extras = await b.extras.subscription_extras(s, c.id, trial.id)
    assert isinstance(extras, SubscriptionExtras)
    assert extras.observed_at is None and extras.traffic_bytes is None, "no panel report yet"
    with raises(NotFound):
        await b.extras.subscription_extras(s, other.id, trial.id)
    with raises(NotFound):
        await b.extras.subscription_extras(s, c.id, "9007199254740990")
