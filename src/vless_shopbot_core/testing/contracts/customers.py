"""Contracts of Customers and Catalog."""

from __future__ import annotations

from ...consent import needs_consent
from ...errors import DomainError, InvalidInput, NotFound
from ...models import CAPABILITIES, QuoteRequest, TgUser
from ._support import buy, contract, customer, first_option, key, new_quote, new_tg_id, raises
from .harness import Harness

# Customers


@contract("Customers")
async def touch_creates_once_and_updates(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    tg_id = new_tg_id()
    first = await b.customers.touch(s, TgUser(id=tg_id, username="example_old"), None)
    again = await b.customers.touch(s, TgUser(id=tg_id, username="example_new"), None)
    assert again.id == first.id and again.tg_user_id == tg_id
    assert again.username == "example_new"
    assert again.started_at == first.started_at and again.ref_code == first.ref_code
    assert first.started_at.tzinfo is not None


@contract("Customers")
async def one_person_in_two_shops_is_two_customers(h: Harness) -> None:
    a, other = await h.new_shop(), await h.new_shop()
    tg_id = new_tg_id()
    in_a = await customer(h, a, tg_id)
    in_other = await customer(h, other, tg_id, accept=False)
    assert in_a.id != in_other.id
    assert in_other.terms_accepted_at is None, "consent belongs to one shop"
    ob = h.backends(other)
    docs = await ob.legal.current(other)
    assert docs is not None
    with raises(NotFound):
        await ob.customers.accept_terms(other, in_a.id, docs)
    with raises(NotFound):
        await ob.customers.set_receipt_email(other, in_a.id, "user@mail.example")


@contract("Customers")
async def ref_code_links_the_referrer_on_the_first_update_only(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    b = h.backends(s)
    referrer = await customer(h, s)
    stranger = await customer(h, other)
    invited = await customer(h, s, start=f"ref_{referrer.ref_code}")
    assert invited.referred_by_id == referrer.id
    late = await customer(h, s)
    user = TgUser(id=late.tg_user_id or 0, username="example_user")
    late = await b.customers.touch(s, user, f"ref_{referrer.ref_code}")
    assert late.referred_by_id is None, "a link does not bind an existing customer"
    foreign = await customer(h, s, start=f"ref_{stranger.ref_code}")
    if stranger.ref_code != referrer.ref_code:
        assert foreign.referred_by_id != stranger.id, "a code of another shop binds nobody"


@contract("Customers")
async def accept_terms_records_current_editions(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    fresh = await customer(h, s, accept=False)
    docs = await b.legal.current(s)
    assert docs is not None
    assert needs_consent(fresh, docs)
    accepted = await b.customers.accept_terms(s, fresh.id, docs)
    assert not needs_consent(accepted, docs)
    assert accepted.terms_accepted_at is not None and accepted.terms_accepted_at.tzinfo


@contract("Customers")
async def receipt_email_can_be_set_and_cleared(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    user = TgUser(id=c.tg_user_id or 0, username="example_user", first_name="Example")
    await b.customers.set_receipt_email(s, c.id, "user@mail.example")
    assert (await b.customers.touch(s, user, None)).email == "user@mail.example"
    await b.customers.set_receipt_email(s, c.id, None)
    assert (await b.customers.touch(s, user, None)).email is None
    with raises(InvalidInput):
        await b.customers.set_receipt_email(s, c.id, "not an email")


# Catalog


@contract("Catalog")
async def capabilities_are_known(h: Harness) -> None:
    s = await h.new_shop()
    found = await h.backends(s).catalog.capabilities(s)
    assert isinstance(found, frozenset) and found <= set(CAPABILITIES), found


@contract("Catalog")
async def tariffs_for_new_have_priced_periods(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    tariffs = await b.catalog.tariffs(s, c.id, "new", None)
    assert len({t.tier_level for t in tariffs}) >= 2
    option_ids = [o.id for t in tariffs for o in t.options]
    assert len(option_ids) == len(set(option_ids)) and option_ids
    for tariff in tariffs:
        for option in tariff.options:
            assert option.days > 0 and option.months > 0
            assert option.price_kop is not None or option.price_stars is not None


@contract("Catalog")
async def trial_is_offered_until_used(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    offer = await b.catalog.trial(s, c.id)
    assert offer is not None and offer.days > 0
    await b.subscriptions.start_trial(s, c.id, key(s))
    assert await b.catalog.trial(s, c.id) is None


@contract("Catalog")
async def quote_echoes_the_request_and_expires_later(h: Harness) -> None:
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    tariff, option = await first_option(b, s, c.id)
    quote = await new_quote(b, s, c.id)
    assert quote.request.option_id == option.id and quote.tariff_id == tariff.id
    assert quote.kind == "purchase" and quote.grants_days == option.days
    assert quote.total_kop >= 0 and quote.expires_at > b.clock.now()
    assert quote.id


@contract("Catalog")
async def quote_for_a_foreign_subscription_is_not_found(h: Harness) -> None:
    s, other = await h.new_shop(), await h.new_shop()
    b = h.backends(s)
    owner, intruder = await customer(h, s), await customer(h, s)
    _, settled = await buy(h, s, owner)
    sub_id = settled.subscription_id
    assert sub_id is not None
    tariff, option = await first_option(b, s, owner.id)
    renew = QuoteRequest(purpose="renew", option_id=option.id, subscription_id=sub_id)
    with raises(NotFound):
        await b.catalog.quote(s, intruder.id, renew)
    with raises(NotFound):
        await b.catalog.tariffs(s, intruder.id, "renew", sub_id)
    with raises(NotFound):
        await h.backends(other).catalog.quote(other, owner.id, renew)
    with raises(DomainError):
        await b.catalog.quote(s, owner.id, QuoteRequest(purpose="new", option_id="missing"))
