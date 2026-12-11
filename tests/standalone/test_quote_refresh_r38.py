"""A paid change of a subscription reads that subscription from the panel first (row 3.8).

The old bot refreshed the selected subscription from the panel before offering a renewal, a
tariff change or extra devices, refreshed nothing else, and refused with `panel_sync_required`
when the panel could not be read, so no price was built on stale facts. In standalone the store
asks the engine for that read before every quote of such a change
(`StandaloneCatalog._engine_quote` → `Commerce._refresh_for_price`); a new purchase reads no
panel. The choices screens show the tariff's prices, the quote itself is built after the read.
All data is made up.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from vless_shopbot_core.errors import Conflict
from vless_shopbot_core.models import QuoteRequest
from vless_shopbot_core.testing.contracts._support import customer
from vless_shopbot_infrastructure.commerce import Commerce
from vless_shopbot_infrastructure.db import Order

from .test_store_gaps import change, new, pay, renew

KINDS = ["renew", "upgrade", "extra_devices", "downgrade"]


@pytest.fixture
def reads(monkeypatch) -> list[tuple[int, str | None]]:
    """(account, subscription) of every panel read of the engine, which then runs as it is."""
    made: list[tuple[int, str | None]] = []
    original = Commerce._refresh_panel

    def spy(self, account_id, subscription_id=None):
        made.append((int(account_id), subscription_id))
        return original(self, account_id, subscription_id)

    monkeypatch.setattr(Commerce, "_refresh_panel", spy)
    return made


def request_of(kind: str, sub_id: str) -> QuoteRequest:
    if kind == "renew":
        return renew(sub_id, None)
    if kind == "extra_devices":
        return QuoteRequest(purpose="extra_devices", subscription_id=sub_id, extra_devices=1)
    return change(sub_id, "base" if kind == "downgrade" else "plus")


async def bought(h, s, kind: str):
    """A customer with two paid subscriptions, so a read of the wrong one would show."""
    option = "plus:30" if kind == "downgrade" else "base:30"
    c = await customer(h, s)
    _, first = await pay(h, s, c, new(option))
    await pay(h, s, c, new(option))
    return c, first.subscription_id


def orders(h, s) -> int:
    with h.shop(s).db.transaction() as session:
        return session.scalar(select(func.count()).select_from(Order))


@pytest.mark.parametrize("kind", KINDS)
async def test_a_paid_change_reads_only_its_subscription(standalone_harness, reads, kind):
    h = standalone_harness
    s = await h.new_shop()
    c, sub_id = await bought(h, s, kind)
    assert reads == []  # a new purchase reads no panel
    await h.backends(s).catalog.quote(s, c.id, request_of(kind, sub_id))
    assert reads and set(reads) == {(int(c.id), sub_id)}, reads


@pytest.mark.parametrize("kind", KINDS)
async def test_a_failed_panel_read_refuses_the_price(standalone_harness, monkeypatch, kind):
    h = standalone_harness
    s = await h.new_shop()
    c, sub_id = await bought(h, s, kind)
    before = orders(h, s)

    def unreadable(self, account_id, subscription_id=None):
        return {subscription_id: {"status": "error", "error": "panel_unavailable"}}

    monkeypatch.setattr(Commerce, "_refresh_panel", unreadable)
    with pytest.raises(Conflict) as refused:
        await h.backends(s).catalog.quote(s, c.id, request_of(kind, sub_id))
    assert refused.value.code == "panel_sync_required"
    assert orders(h, s) == before
