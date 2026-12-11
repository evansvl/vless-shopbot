"""Store ports of standalone beyond the contracts: documents, quotes, sales, ban (row 2.2)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from shop_bot.standalone import StandaloneContext, store
from shop_bot.standalone.jobs import stored_record
from shop_bot.standalone.store import COMMERCE_KEY, StoreNotConfigured
from shop_bot.standalone.store.storefront import NO_DOCUMENTS
from vless_shopbot_core.consent import needs_consent
from vless_shopbot_core.errors import Forbidden, NotFound, Stale
from vless_shopbot_core.models import QuoteRequest, ShopScope, TgUser
from vless_shopbot_core.money.balance import stars_for_kop
from vless_shopbot_core.testing.contracts._support import customer, first_option, key
from vless_shopbot_infrastructure.db import Account, Block, Database, Job, Setting

from .hooks.store import LEGAL

SCOPE = ShopScope(shop_id="instance", bot_id="shop", bot_code="std001", tg_bot_id=7_100_000_001)


async def test_a_new_text_is_a_new_numbered_edition_and_asks_consent_again(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    first = await b.legal.current(s)
    assert first is not None and first.terms.version == 1 and first.terms.template_version is None
    changed = {**LEGAL, "documents": [dict(d) for d in LEGAL["documents"]]}
    changed["documents"][0]["version"] = "2"
    changed["contents"] = {**LEGAL["contents"], "offer": [{"type": "text", "text": "New terms."}]}
    with h.shop(s).db.transaction() as session:
        session.get(Setting, "legal").value = changed
    second = await b.legal.current(s)
    assert second is not None and second.terms.version == 2 and second.policy.version == 1
    assert second.terms.conditions_hash != first.terms.conditions_hash
    assert await b.legal.current(s) == second, "an edition is numbered once"
    user = TgUser(id=c.tg_user_id or 0, username="example_user")
    assert needs_consent(await b.customers.touch(s, user, None), second)
    with pytest.raises(Stale):
        await b.customers.accept_terms(s, c.id, first)
    accepted = await b.customers.accept_terms(s, c.id, second)
    assert not needs_consent(accepted, second)


async def test_quote_lines_add_up_and_stars_follow_the_rate(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    tariff, option = await first_option(b, s, c.id)
    request = QuoteRequest(purpose="new", option_id=option.id, tariff_id=tariff.id, method="stars")
    quote = await b.catalog.quote(s, c.id, request)
    assert sum(line.amount_kop for line in quote.lines) == quote.total_kop == option.price_kop
    rate = (await b.settings.load(s)).settings.payments.stars_rate
    assert rate is not None and quote.total_stars == stars_for_kop(quote.total_kop, rate)
    assert quote.device_limit == tariff.devices.included and quote.extra_devices == 0


async def test_maintenance_closes_sales(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    await h.close_sales(s)
    status = await b.storefront.status(s)
    assert status.reasons == ("maintenance",) and not status.can_sell_new


async def test_without_documents_the_shop_sells_and_warns_the_owner(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    db = h.shop(s).db
    status = await b.storefront.status(s)
    assert status.can_sell_new and status.reasons == ()
    with db.transaction() as session:
        assert stored_record(session, NO_DOCUMENTS.kind, NO_DOCUMENTS.id) is None
    with db.transaction() as session:
        session.get(Setting, "legal").value = {"documents": [], "contents": {}}
    status = await b.storefront.status(s)
    assert status.can_sell_new and status.reasons == ()
    assert await b.legal.current(s) is None
    with db.transaction() as session:
        warning = stored_record(session, NO_DOCUMENTS.kind, NO_DOCUMENTS.id)
        assert warning is not None and not warning.resolved
    c = await customer(h, s, accept=False)
    trial = await b.subscriptions.start_trial(s, c.id, key(s))  # no consent without documents
    assert trial.is_trial
    with db.transaction() as session:
        session.get(Setting, "legal").value = LEGAL
    assert (await b.storefront.status(s)).can_sell_new
    with db.transaction() as session:
        assert stored_record(session, NO_DOCUMENTS.kind, NO_DOCUMENTS.id).resolved


async def test_a_banned_customer_gets_no_trial(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    now = b.clock.now()
    with h.shop(s).db.transaction() as session:
        session.add(
            Block(
                context=f"account:{c.id}",
                rule="owner",
                count=1,
                threshold=1,
                started_at=now,
                ends_at=now + timedelta(days=1),
            )
        )
    user = TgUser(id=c.tg_user_id or 0, username="example_user")
    assert (await b.customers.touch(s, user, None)).banned
    with pytest.raises(Forbidden):
        await b.subscriptions.start_trial(s, c.id, key(s))
    assert await b.subscriptions.list(s, c.id) == []


async def test_a_scope_of_another_shop_sees_nothing(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    other = replace(s, shop_id="another-installation")
    with pytest.raises(NotFound):
        await b.customers.touch(other, TgUser(id=c.tg_user_id or 0), None)
    with pytest.raises(NotFound):
        await b.legal.current(other)
    assert await b.subscriptions.get(other, c.id, "missing") is None


def test_the_store_refuses_to_run_without_the_installations_commerce():
    ctx = StandaloneContext(db=MagicMock(spec=Database), scope=SCOPE, env={})
    with pytest.raises(StoreNotConfigured, match="store.commerce"):
        store.make(ctx)
    assert COMMERCE_KEY not in ctx.extra, "no plain Commerce is made behind the builder's back"


async def test_an_update_lifts_the_telegram_block_with_a_new_generation(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    key_ = f"telegram-activity:{c.id}"
    with h.shop(s).db.transaction() as session:
        session.get(Account, int(c.id)).telegram_notifications_blocked = True
    user = TgUser(id=c.tg_user_id or 0, username="example_user")
    await b.customers.touch(s, user, None)
    with h.shop(s).db.transaction() as session:
        assert not session.get(Account, int(c.id)).telegram_notifications_blocked
        first = session.get(Setting, key_).value["generation"]
    await b.customers.touch(s, user, None)
    with h.shop(s).db.transaction() as session:
        assert session.get(Setting, key_).value["generation"] == first, "nothing to fence off"


async def test_an_update_fences_an_outbox_message_being_sent(standalone_harness):
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    with h.shop(s).db.transaction() as session:
        session.add(
            Job(
                key=f"outbox:customer:{c.id}:example",
                kind="outbox_message",
                account_id=int(c.id),
                payload={},
                state="sending",
            )
        )
    await b.customers.touch(s, TgUser(id=c.tg_user_id or 0, username="example_user"), None)
    with h.shop(s).db.transaction() as session:
        marker = session.get(Setting, f"telegram-activity:{c.id}")
        assert marker is not None and marker.value["generation"], "a 403 of it cannot re-block"
