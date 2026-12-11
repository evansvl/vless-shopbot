"""The terms edition of an order placed without an invoice (`Payments.redeem`, spec 3.3, 8.6)."""

from __future__ import annotations

from sqlalchemy import select

from shop_bot.standalone.payments import SNAPSHOT_KEY
from vless_shopbot_core.models import QuoteRequest
from vless_shopbot_core.testing.contracts._support import customer, fact, key, open_payment
from vless_shopbot_infrastructure.db import Quote


async def test_a_second_redeem_keeps_the_edition_of_the_placed_order(standalone_harness):
    """Review of fb9f105: a redeem of the same quote with a new key gets the placed order
    back; it must not write the current edition over the one the order was placed under."""
    h = standalone_harness
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    tariffs = await b.catalog.tariffs(s, c.id, "new", None)
    top = max(tariffs, key=lambda t: t.tier_level)
    request = QuoteRequest(purpose="new", option_id=top.options[0].id, tariff_id=top.id)
    payment = await open_payment(b, s, c, await b.catalog.quote(s, c.id, request))
    sub_id = (await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))).subscription_id
    lower = [
        t
        for t in await b.catalog.tariffs(s, c.id, "change", sub_id)
        if t.tier_level < top.tier_level
    ]
    change = QuoteRequest(purpose="change", tariff_id=lower[0].id, subscription_id=sub_id)
    quote = await b.catalog.quote(s, c.id, change)
    first = await b.payments.redeem(s, c.id, quote.id, key(s))
    raw = h.shop(s)
    with raw.db.transaction() as session:
        row = session.scalar(select(Quote).where(Quote.id == quote.id))
        saved = row.snapshot[SNAPSHOT_KEY]["terms"]
        assert saved is not None, "the placed order records its edition"
        # Stands for the edition the order was placed under, older than the current one.
        row.snapshot = row.snapshot | {SNAPSHOT_KEY: {"terms": saved | {"version": 999}}}
    again = await b.payments.redeem(s, c.id, quote.id, key(s))
    assert again.subscription_id == first.subscription_id
    with raw.db.transaction() as session:
        row = session.scalar(select(Quote).where(Quote.id == quote.id))
        assert row.snapshot[SNAPSHOT_KEY]["terms"]["version"] == 999
