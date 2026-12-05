"""Contracts of Subscriptions, Promos and PanelBackend."""

from __future__ import annotations

import asyncio
from datetime import timedelta

from ...errors import (
    Conflict,
    InvalidInput,
    LimitReached,
    NotFound,
    SalesClosed,
    TemporaryFailure,
    TermsRequired,
)
from ...models import Promo, Subscription
from ._support import buy, capability, contract, customer, first_option, key, raises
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
