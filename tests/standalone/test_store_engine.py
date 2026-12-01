"""Store quotes applied by the engine's own fulfilment (row 2.2 review: wrap, do not rewrite).

Orders are placed and paid as the engine's local test orders (`create_order`, `test_pay`), the
fulfilment `Payments` (row 2.3) runs too. After every kind of order the engine's
`apply_segment_boundaries` must keep what was paid.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from sunrise_infrastructure import panel_entitlements
from sunrise_infrastructure.commerce import Commerce
from sunrise_infrastructure.customer_operations import CustomerOperations
from sunrise_infrastructure.db import Job, Product, Segment, Setting
from sunrise_infrastructure.db import Subscription as SubscriptionRow
from sunrise_infrastructure.promos import Promos as EnginePromos
from vless_shopbot_core.errors import DomainError, InvalidInput, TemporaryFailure
from vless_shopbot_core.models import Promo, QuoteRequest
from vless_shopbot_core.testing.contracts._support import customer, key

from .races import race


async def _order(h, s, c, request):
    """Quote, order and pay through the engine; the quote is the store's."""
    b = h.backends(s)
    quote = await b.catalog.quote(s, c.id, request)
    engine = Commerce(h.shop(s).db, local_test=True)
    order = engine.create_order(int(c.id), quote.id, key(s), "bot")
    engine.test_pay(int(c.id), order["id"])
    engine.apply_segment_boundaries()
    return quote, engine


def _sub(h, s, sub_id):
    with h.shop(s).db.transaction() as session:
        sub = session.get(SubscriptionRow, sub_id)
        segments = list(
            session.scalars(
                select(Segment).where(Segment.subscription_id == sub_id).order_by(Segment.starts_at)
            )
        )
        session.expunge_all()
        return sub, segments


async def test_every_order_kind_survives_the_segment_boundaries(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    await _order(h, s, c, QuoteRequest(purpose="new", option_id="base:30"))
    (view,) = await b.subscriptions.list(s, c.id)
    steps = [
        QuoteRequest(purpose="change", tariff_id="plus", subscription_id=view.id),
        QuoteRequest(purpose="extra_devices", extra_devices=2, subscription_id=view.id),
        QuoteRequest(purpose="change", tariff_id="base", subscription_id=view.id),
        QuoteRequest(
            purpose="renew", option_id="base:30", subscription_id=view.id, extra_devices=2
        ),
    ]
    for request in steps:
        quote, _ = await _order(h, s, c, request)
        sub, _ = _sub(h, s, view.id)
        assert (sub.product_id, sub.devices_limit) == (quote.tariff_id, quote.device_limit), (
            request.purpose
        )
    current = await b.subscriptions.get(s, c.id, view.id)
    assert current is not None and current.device_limit == 5 and current.extra_devices == 2


async def test_an_upgrade_keeps_a_prepaid_renewal_as_it_was_paid(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    await _order(h, s, c, QuoteRequest(purpose="new", option_id="base:30"))
    (view,) = await b.subscriptions.list(s, c.id)
    await _order(
        h, s, c, QuoteRequest(purpose="renew", option_id="base:30", subscription_id=view.id)
    )
    _, (first, renewal) = _sub(h, s, view.id)
    upgrade, _ = await _order(
        h, s, c, QuoteRequest(purpose="change", tariff_id="plus", subscription_id=view.id)
    )
    assert upgrade.kind == "upgrade" and upgrade.total_kop > 0
    sub, segments = _sub(h, s, view.id)
    assert [x.product_id for x in segments] == ["plus", "base"], "only the paid period changes"
    assert segments[1].starts_at == renewal.starts_at and segments[1].ends_at == renewal.ends_at
    with h.shop(s).db.transaction() as session:
        row = session.get(SubscriptionRow, view.id)
        at = first.ends_at + timedelta(hours=1)
        assert panel_entitlements.current_segment(session, row, at).product_id == "base"
    assert sub.product_id == "plus" and sub.expires_at == renewal.ends_at


async def test_after_a_downgrade_an_upgrade_and_devices_are_priced_or_refused(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    await _order(h, s, c, QuoteRequest(purpose="new", option_id="plus:30"))
    (view,) = await b.subscriptions.list(s, c.id)
    down, _ = await _order(
        h, s, c, QuoteRequest(purpose="change", tariff_id="base", subscription_id=view.id)
    )
    assert down.kind == "downgrade" and down.total_kop == 0
    sub, _ = _sub(h, s, view.id)
    assert sub.expires_at > view.expires_at, "the rest of the term stretches at the lower price"
    for request in (
        QuoteRequest(purpose="change", tariff_id="plus", subscription_id=view.id),
        QuoteRequest(purpose="extra_devices", extra_devices=1, subscription_id=view.id),
    ):
        try:
            quote = await b.catalog.quote(s, c.id, request)
        except DomainError:
            continue  # refused with a domain error, never a crash
        assert quote.total_kop >= 0


async def test_changes_the_engine_cannot_do_are_refused(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    await _order(h, s, c, QuoteRequest(purpose="new", option_id="base:30"))
    (view,) = await b.subscriptions.list(s, c.id)
    with pytest.raises(InvalidInput):  # the engine renews with the subscription's limit
        await b.catalog.quote(
            s,
            c.id,
            QuoteRequest(
                purpose="renew", option_id="base:30", subscription_id=view.id, extra_devices=1
            ),
        )
    with pytest.raises(InvalidInput):  # extra devices come after the purchase
        await b.catalog.quote(
            s, c.id, QuoteRequest(purpose="new", option_id="base:30", extra_devices=1)
        )
    with h.shop(s).db.transaction() as session:
        session.get(Product, "plus").included_devices = 5
    assert await b.catalog.tariffs(s, c.id, "change", view.id) == []
    change = QuoteRequest(purpose="change", tariff_id="plus", subscription_id=view.id)
    with pytest.raises(InvalidInput):  # another number of included devices waits for row 3.4
        await b.catalog.quote(s, c.id, change)
    with h.shop(s).db.transaction() as session:
        plus = session.get(Product, "plus")
        plus.included_devices = 3
        plus.presentation = {**plus.presentation, "eligibility": {"allow_upgrade": False}}
    assert await b.catalog.tariffs(s, c.id, "change", view.id) == []
    with pytest.raises(InvalidInput):
        await b.catalog.quote(s, c.id, change)


async def test_a_new_link_queues_the_engines_credential_rotation(standalone_harness, monkeypatch):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))
    await b.subscriptions.request_new_link(s, c.id, trial.id, key(s))  # not in the panel yet
    with h.shop(s).db.transaction() as session:
        kinds = {j.kind for j in session.scalars(select(Job))}
        assert "credential_rotate" not in kinds and "provision" in kinds
        session.get(SubscriptionRow, trial.id).panel_user_id = 4242
    monkeypatch.setattr(CustomerOperations, "_binding", lambda self, *_: {"panel_user_id": 4242})
    request_key = key(s)
    await b.subscriptions.request_new_link(s, c.id, trial.id, request_key)
    await b.subscriptions.request_new_link(s, c.id, trial.id, request_key)
    with h.shop(s).db.transaction() as session:
        rotations = list(session.scalars(select(Job).where(Job.kind == "credential_rotate")))
        assert len(rotations) == 1 and rotations[0].payload["subscription_id"] == trial.id
        assert not list(session.scalars(select(Setting).where(Setting.key.like("revoke-link:%"))))


async def test_the_last_use_of_a_free_days_code_goes_to_one_customer(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    first, second = await customer(h, s), await customer(h, s)
    await h.add_promo(
        s, Promo(code="EXAMPLEONE", reward_type="free_days", reward_days=7, tariff_id="base")
    )
    with h.shop(s).db.transaction() as session:
        row = session.get(Setting, "discounts")
        promos = [dict(p, total_limit=1) for p in row.value["promos"]]
        row.value = {**row.value, "promos": promos}
    assert b.promos is not None
    outcomes = await race(
        lambda: b.promos.apply_days(s, first.id, "EXAMPLEONE", None, key(s)),
        lambda: b.promos.apply_days(s, second.id, "EXAMPLEONE", None, key(s)),
    )
    assert sum(o.ok for o in outcomes) == 1, outcomes
    assert all(o.ok or isinstance(o.error, InvalidInput) for o in outcomes), outcomes


async def test_the_trial_tariff_is_picked_as_the_running_bot_does(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    with h.shop(s).db.transaction() as session:
        session.add(
            Product(
                id="aaa-hidden",
                code="aaa-hidden",
                name="Скрытый",
                tier_level=0,
                price=100,
                currency="RUB",
                included_devices=1,
                internal_squad_uuid="00000000-0000-4000-8000-00000000b003",
                presentation={"visible_bot": False},
            )
        )
    offer = await b.catalog.trial(s, c.id)
    assert offer is not None and offer.tariff_id == "aaa-hidden"  # port/trials.py: tier, then id


async def test_free_days_lost_after_the_claim_are_given_again_on_repeat(
    standalone_harness, monkeypatch
):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    await h.add_promo(
        s, Promo(code="EXAMPLE7", reward_type="free_days", reward_days=7, tariff_id="base")
    )
    claim = EnginePromos.claim

    def claim_then_lose(self, *args, **kwargs):
        claim(self, *args, **kwargs)  # the days are committed
        raise OperationalError("SELECT 1", {}, Exception("example connection lost"))

    monkeypatch.setattr(EnginePromos, "claim", claim_then_lose)
    request_key = key(s)
    assert b.promos is not None
    with pytest.raises(TemporaryFailure):
        await b.promos.apply_days(s, c.id, "EXAMPLE7", None, request_key)
    monkeypatch.setattr(EnginePromos, "claim", claim)
    first = await b.promos.apply_days(s, c.id, "EXAMPLE7", None, request_key)
    again = await b.promos.apply_days(s, c.id, "EXAMPLE7", None, request_key)
    assert first == again and first.expires_at == b.clock.now() + timedelta(days=7)
    with h.shop(s).db.transaction() as session:
        assert len(list(session.scalars(select(Segment)))) == 1, "the days are granted once"
    with pytest.raises(InvalidInput):
        await b.promos.apply_days(s, c.id, "EXAMPLE7", None, key(s))
