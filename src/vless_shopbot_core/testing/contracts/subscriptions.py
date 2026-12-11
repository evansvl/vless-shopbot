"""Contracts of Subscriptions, Promos and PanelBackend."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from ...errors import (
    Conflict,
    Forbidden,
    InvalidInput,
    LimitReached,
    NotFound,
    SalesClosed,
    TemporaryFailure,
    TermsRequired,
)
from ...models import Promo, QuoteRequest, ShopScope, Subscription
from ...ports import Backends
from ._support import (
    buy,
    capability,
    contract,
    customer,
    first_option,
    key,
    raises,
    renew_quote,
)
from .harness import Harness

# Subscriptions


@contract("Subscriptions")
async def trial_is_granted_once_per_customer(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    first_key = key(s)
    trial = await b.subscriptions.start_trial(s, c.id, first_key)
    assert trial.is_trial and trial.status == "active"
    assert trial.expires_at > b.clock.now()
    again = await b.subscriptions.start_trial(s, c.id, first_key)
    assert again.id == trial.id and again.expires_at == trial.expires_at
    with raises(Conflict):
        await b.subscriptions.start_trial(s, c.id, key(s))
    assert [sub.id for sub in await b.subscriptions.list(s, c.id)] == [trial.id]
    assert trial.id in await h.sync_requests(s)


@contract("Subscriptions")
async def trial_is_refused_after_a_purchase(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    await buy(h, s, c)
    assert await b.catalog.trial(s, c.id) is None
    with raises(Conflict) as caught:
        await b.subscriptions.start_trial(s, c.id, key(s))
    assert getattr(caught.value, "code", None) == "trial_used"
    assert len(await b.subscriptions.list(s, c.id)) == 1


@contract("Subscriptions")
async def trial_is_refused_when_switched_off(h: Harness) -> None:
    s = await h.new_shop()
    await h.store_raw_setting(s, "trial.days", 0)
    b = h.backends(s)
    c = await customer(h, s)
    assert await b.catalog.trial(s, c.id) is None
    with raises(Conflict) as caught:
        await b.subscriptions.start_trial(s, c.id, key(s))
    assert getattr(caught.value, "code", None) == "trial_disabled"
    assert await b.subscriptions.list(s, c.id) == []


@contract("Subscriptions")
async def concurrent_trials_grant_one(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    results = await asyncio.gather(
        b.subscriptions.start_trial(s, c.id, key(s)),
        b.subscriptions.start_trial(s, c.id, key(s)),
        return_exceptions=True,
    )
    granted = [r for r in results if isinstance(r, Subscription)]
    refused = [r for r in results if isinstance(r, Conflict)]
    assert len(granted) == 1 and len(refused) == 1, results
    assert len(await b.subscriptions.list(s, c.id)) == 1


@contract("Subscriptions")
async def trial_needs_terms_and_open_sales(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s, accept=False)
    with raises(TermsRequired):
        await b.subscriptions.start_trial(s, c.id, key(s))
    assert await b.subscriptions.list(s, c.id) == []
    other = await customer(h, s)
    await h.close_sales(s)
    with raises(SalesClosed):
        await b.subscriptions.start_trial(s, other.id, key(s))
    assert await b.subscriptions.list(s, other.id) == []


@contract("Subscriptions")
async def trial_survives_a_temporary_failure(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    request_key = key(s)
    await h.fail_next(s, "start_trial")
    with raises(TemporaryFailure):
        await b.subscriptions.start_trial(s, c.id, request_key)
    assert await b.subscriptions.list(s, c.id) == []
    trial = await b.subscriptions.start_trial(s, c.id, request_key)
    assert [sub.id for sub in await b.subscriptions.list(s, c.id)] == [trial.id]


@contract("Subscriptions")
async def foreign_subscription_is_invisible(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    b = h.backends(s)
    owner, intruder = await customer(h, s), await customer(h, s)
    trial = await b.subscriptions.start_trial(s, owner.id, key(s))
    assert await b.subscriptions.get(s, intruder.id, trial.id) is None
    assert await b.subscriptions.get(s, owner.id, "missing") is None
    assert await b.subscriptions.list(s, intruder.id) == []
    with raises(NotFound):
        await b.subscriptions.connection(s, intruder.id, trial.id)
    with raises(NotFound):
        await b.subscriptions.request_new_link(s, intruder.id, trial.id, key(s))
    twin = await customer(h, other, owner.tg_user_id)
    ob = h.backends(other)
    assert await ob.subscriptions.get(other, twin.id, trial.id) is None
    assert await ob.subscriptions.list(other, twin.id) == []
    assert await ob.subscriptions.get(other, owner.id, trial.id) is None


@contract("Subscriptions")
async def connection_and_new_link(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))
    info = await b.subscriptions.connection(s, c.id, trial.id)
    assert info.subscription_id == trial.id
    assert info.url is None or info.url.startswith("https://")
    request_key = key(s)
    await b.subscriptions.request_new_link(s, c.id, trial.id, request_key)
    await b.subscriptions.request_new_link(s, c.id, trial.id, request_key)
    assert trial.id in await h.sync_requests(s)


REFUSED = (Conflict, Forbidden, SalesClosed)
"""How a port refuses a change of a held subscription (row 3.8)."""


async def _bound_trial(h: Harness, s: ShopScope) -> tuple[str, Subscription]:
    """A customer's trial with a panel device, so the panel knows its user."""
    b = h.backends(s)
    c = await customer(h, s)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))
    await h.add_device(s, trial.id, "example-hwid-1")
    return c.id, trial


async def _change_requests(
    b: Backends, s: ShopScope, customer_id: str, subscription: Subscription
) -> list[QuoteRequest]:
    """A tariff change to every other tariff of the shop and one extra device (review of
    578503e): the quotes an older card's buttons would ask for."""
    tariffs = await b.catalog.tariffs(s, customer_id, "new", None)
    others = [t.id for t in tariffs if t.id != subscription.tariff_id]
    changes = [
        QuoteRequest(purpose="change", tariff_id=tariff, subscription_id=subscription.id)
        for tariff in others or [subscription.tariff_id]
    ]
    extra = QuoteRequest(purpose="extra_devices", subscription_id=subscription.id, extra_devices=1)
    return [*changes, extra]


@contract("Subscriptions")
async def held_subscription_offers_nothing(h: Harness) -> None:
    """A held or deleted subscription gives no link, no devices and no change (row 3.8).

    This holds at the port, whatever the core shows: an adapter that forgot to map
    `retention` still hands out nothing.
    """
    states = h.hold_states()
    assert "archived" in states, "every backend can delete a subscription from the panel"
    for state in states:
        s = await h.new_shop()
        b = h.backends(s)
        cid, trial = await _bound_trial(h, s)
        await h.hold_subscription(s, trial.id, state)
        held = await b.subscriptions.get(s, cid, trial.id)
        assert held is not None and held.retention != "none", state
        assert (await b.subscriptions.connection(s, cid, trial.id)).url is None, state
        assert await b.panel.devices(s, held) == [], state
        syncs, jobs = await h.sync_requests(s), await h.jobs(s)
        with raises(*REFUSED):
            await b.panel.remove_devices(s, held, ["example-hwid-1"], False, key(s))
        with raises(*REFUSED):
            await b.subscriptions.request_new_link(s, cid, trial.id, key(s))
        with raises(*REFUSED):
            await renew_quote(b, s, cid, trial.id)
        for request in await _change_requests(b, s, cid, trial):
            with raises(*REFUSED):
                await b.catalog.quote(s, cid, request)
        assert await h.sync_requests(s) == syncs, state
        assert await h.jobs(s) == jobs, state


@contract("Subscriptions")
async def retention_stays_within_declared_states(h: Harness) -> None:
    """The port reports each hold the harness declares as itself, never as "none" (row 3.8).

    A hold state the harness does not declare never reaches the core from this backend; the
    core still reads any value but "none" as held.
    """
    for state in h.hold_states():
        s = await h.new_shop()
        b = h.backends(s)
        cid, trial = await _bound_trial(h, s)
        await h.hold_subscription(s, trial.id, state)
        held = await b.subscriptions.get(s, cid, trial.id)
        assert held is not None and held.retention == state, (state, held)
        assert [sub.retention for sub in await b.subscriptions.list(s, cid)] == [state]


@contract("Subscriptions")
async def open_rotation_hides_the_link(h: Harness) -> None:
    """While «Сбросить ссылку» runs or waits for the owner, the link is not handed out and a
    second request starts nothing new (row 3.8)."""
    for review in (False, True):
        s = await h.new_shop()
        b = h.backends(s)
        cid, trial = await _bound_trial(h, s)
        await h.open_rotation(s, trial.id, review)
        rotating = await b.subscriptions.get(s, cid, trial.id)
        assert rotating is not None
        assert rotating.rotation == ("review" if review else "pending"), rotating
        assert (await b.subscriptions.connection(s, cid, trial.id)).url is None
        syncs = await h.sync_requests(s)
        try:
            await b.subscriptions.request_new_link(s, cid, trial.id, key(s))
        except Conflict:
            pass
        assert await h.sync_requests(s) == syncs
        assert (await b.subscriptions.connection(s, cid, trial.id)).url is None


@contract("Subscriptions")
async def claim_counts_attempts_and_stops_at_the_limit(h: Harness) -> None:
    s = await h.new_shop()
    await capability(h, s, "claim")
    b = h.backends(s)
    c = await customer(h, s)
    link = "https://sub.old-vpn.example/unknown-link"
    first_key = key(s)
    first = await b.subscriptions.claim(s, c.id, link, first_key)
    assert first.status == "not_found" and first.subscription is None
    assert await b.subscriptions.claim(s, c.id, link, first_key) == first
    left = first.attempts_left
    while left > 0:
        result = await b.subscriptions.claim(s, c.id, link, key(s))
        assert result.attempts_left == left - 1
        left = result.attempts_left
    with raises(LimitReached) as caught:
        await b.subscriptions.claim(s, c.id, link, key(s))
    error = caught.value
    assert isinstance(error, LimitReached)
    assert error.retry_at is None or error.retry_at > b.clock.now()


@contract("Subscriptions")
async def profile_counts_subscriptions_and_spending(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    empty = await b.subscriptions.profile(s, c.id)
    assert (empty.subscriptions, empty.spent_kop, empty.spent_stars) == (0, 0, 0)
    payment, _ = await buy(h, s, c)
    profile = await b.subscriptions.profile(s, c.id)
    assert profile.subscriptions == 1 and profile.spent_kop == payment.amount_kop
    assert profile.since.tzinfo is not None


# Promos


@contract("Promos")
async def activate_remembers_a_discount_code(h: Harness) -> None:
    s = await h.new_shop()
    await capability(h, s, "promos")
    b = h.backends(s)
    assert b.promos is not None
    c = await customer(h, s)
    assert await b.promos.active(s, c.id) is None
    await h.add_promo(s, Promo(code="EXAMPLE10", reward_type="percent", percent=10))
    promo = await b.promos.activate(s, c.id, "EXAMPLE10")
    assert promo.code == "EXAMPLE10" and promo.reward_type == "percent"
    active = await b.promos.active(s, c.id)
    assert active is not None and active.code == "EXAMPLE10"


@contract("Promos")
async def a_new_code_replaces_the_pending_one(h: Harness) -> None:
    """Spec 4.5 step 4: the new percent or ruble code takes the place of the remembered one."""
    s = await h.new_shop()
    await capability(h, s, "promos")
    b = h.backends(s)
    assert b.promos is not None
    c = await customer(h, s)
    await h.add_promo(s, Promo(code="EXAMPLE10", reward_type="percent", percent=10))
    await h.add_promo(s, Promo(code="EXAMPLE300", reward_type="fixed", amount_kop=30_000))
    await b.promos.activate(s, c.id, "EXAMPLE10")
    replaced = await b.promos.activate(s, c.id, "EXAMPLE300")
    assert replaced.code == "EXAMPLE300" and replaced.reward_type == "fixed"
    active = await b.promos.active(s, c.id)
    assert active is not None and active.code == "EXAMPLE300"
    again = await b.promos.activate(s, c.id, "EXAMPLE10")
    assert again.code == "EXAMPLE10"
    active = await b.promos.active(s, c.id)
    assert active is not None and active.code == "EXAMPLE10"


@contract("Promos")
async def free_days_keep_the_pending_discount_code(h: Harness) -> None:
    """A free-days code is applied at once (spec 4.5 step 3) and never drops a remembered one."""
    s = await h.new_shop()
    await capability(h, s, "promos")
    b = h.backends(s)
    assert b.promos is not None
    c = await customer(h, s)
    tariff, _ = await first_option(b, s, c.id)
    await h.add_promo(
        s, Promo(code="EXAMPLE7", reward_type="free_days", reward_days=7, tariff_id=tariff.id)
    )
    await h.add_promo(s, Promo(code="EXAMPLE10", reward_type="percent", percent=10))
    _, settled = await buy(h, s, c)
    assert settled.subscription_id is not None
    await b.promos.activate(s, c.id, "EXAMPLE10")
    await b.promos.apply_days(s, c.id, "EXAMPLE7", settled.subscription_id, key(s))
    active = await b.promos.active(s, c.id)
    assert active is not None and active.code == "EXAMPLE10"


@contract("Promos")
async def unknown_or_foreign_code_is_invalid(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    await capability(h, s, "promos")
    await h.add_promo(other, Promo(code="EXAMPLE20", reward_type="percent", percent=20))
    b = h.backends(s)
    assert b.promos is not None
    c = await customer(h, s)
    for code in ("NOSUCHCODE", "EXAMPLE20"):
        with raises(InvalidInput):
            await b.promos.activate(s, c.id, code)
    assert await b.promos.active(s, c.id) is None


@contract("Promos")
async def free_days_apply_once(h: Harness) -> None:
    s = await h.new_shop()
    await capability(h, s, "promos")
    b = h.backends(s)
    assert b.promos is not None
    owner, intruder = await customer(h, s), await customer(h, s)
    tariff, _ = await first_option(b, s, owner.id)
    await h.add_promo(
        s, Promo(code="EXAMPLE7", reward_type="free_days", reward_days=7, tariff_id=tariff.id)
    )
    _, settled = await buy(h, s, owner)
    sub_id = settled.subscription_id
    assert sub_id is not None and settled.grant_end is not None
    with raises(NotFound):
        await b.promos.apply_days(s, intruder.id, "EXAMPLE7", sub_id, key(s))
    request_key = key(s)
    extended = await b.promos.apply_days(s, owner.id, "EXAMPLE7", sub_id, request_key)
    assert extended.id == sub_id
    assert extended.expires_at == settled.grant_end + timedelta(days=7)
    again = await b.promos.apply_days(s, owner.id, "EXAMPLE7", sub_id, request_key)
    assert again.expires_at == extended.expires_at
    with raises(InvalidInput):
        await b.promos.apply_days(s, owner.id, "EXAMPLE7", sub_id, key(s))
    current = await b.subscriptions.get(s, owner.id, sub_id)
    assert current is not None and current.expires_at == extended.expires_at


@contract("Promos")
async def free_days_without_a_subscription_create_one_on_the_codes_tariff(h: Harness) -> None:
    s = await h.new_shop()
    await capability(h, s, "promos")
    b = h.backends(s)
    assert b.promos is not None
    c = await customer(h, s)
    tariffs = await b.catalog.tariffs(s, c.id, "new", None)
    top = max(tariffs, key=lambda t: t.tier_level)
    promo = Promo(code="EXAMPLE14", reward_type="free_days", reward_days=14, tariff_id=top.id)
    await h.add_promo(s, promo)
    created = await b.promos.apply_days(s, c.id, "EXAMPLE14", None, key(s))
    assert created.tariff_id == top.id and created.status == "active"
    assert created.expires_at == b.clock.now() + timedelta(days=14)
    assert [sub.id for sub in await b.subscriptions.list(s, c.id)] == [created.id]


# PanelBackend


@contract("PanelBackend")
async def request_sync_can_be_repeated(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))
    await b.panel.request_sync(s, trial.id)
    await b.panel.request_sync(s, trial.id)
    assert (await h.sync_requests(s)).count(trial.id) == 1


@contract("PanelBackend")
async def devices_are_listed_and_removed(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))
    assert trial.device_limit > 0, "the trial tariff of the standard shop has a device limit"
    await h.add_device(s, trial.id, "example-hwid-1")
    await h.add_device(s, trial.id, "example-hwid-2")
    assert {d.hwid for d in await b.panel.devices(s, trial)} == {
        "example-hwid-1",
        "example-hwid-2",
    }
    first_key = key(s)
    outcome = await b.panel.remove_devices(s, trial, ["example-hwid-1"], False, first_key)
    assert outcome in ("done", "pending")
    again = await b.panel.remove_devices(s, trial, ["example-hwid-1"], False, first_key)
    assert again in ("done", "pending")
    if outcome == "done":
        assert [d.hwid for d in await b.panel.devices(s, trial)] == ["example-hwid-2"]


@contract("PanelBackend")
async def an_unlink_the_panel_cannot_take_sends_nothing(h: Harness) -> None:
    """The panel down: `TemporaryFailure` and nothing sent, so the core can say so (row 3.8).

    The panel's data cannot be verified: `Conflict` code panel_review_required while nothing
    was sent, or the outcome "review" once a request went out; never "done".
    """
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))
    await h.add_device(s, trial.id, "example-hwid-1")
    await h.add_device(s, trial.id, "example-hwid-2")
    both = {"example-hwid-1", "example-hwid-2"}
    await h.panel_fault(s, "down")
    with raises(TemporaryFailure):
        await b.panel.remove_devices(s, trial, ["example-hwid-1"], False, key(s))
    await h.panel_fault(s, None)
    assert {d.hwid for d in await b.panel.devices(s, trial)} == both
    await h.panel_fault(s, "review")
    try:
        outcome = await b.panel.remove_devices(s, trial, ["example-hwid-1"], False, key(s))
    except Conflict as refused:
        assert refused.code == "panel_review_required", refused.code
        await h.panel_fault(s, None)
        assert {d.hwid for d in await b.panel.devices(s, trial)} == both
    else:
        assert outcome == "review", outcome
