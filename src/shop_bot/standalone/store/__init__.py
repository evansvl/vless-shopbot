"""Standalone customers, catalog, subscriptions, promo codes, storefront and documents (row 2.2).

`make(ctx)` returns `(Customers, Catalog, Subscriptions, Promos, Storefront, Legal)` over the
engine tables of `vless_shopbot_infrastructure` (see `common`). The engine `Commerce` they wrap is
`ctx.extra["store.commerce"]`: the runtime builder of the installation (row 3.1) puts its runtime
`Commerce` there (panel, runtime policy, scope); without it `make` raises `StoreNotConfigured`. Helpers for `Payments` (row 2.3) through `ctx.port(...)`, each inside the
caller's `ctx.transaction()`:

- `catalog.stored_quote_in(session, customer_id, quote_id) -> StoredQuote`: the core `Quote` of
  `Catalog.quote`, its owner, promo code and engine snapshot; foreign: `NotFound`;
- paid orders are applied by the engine's fulfilment (`Commerce._fulfill`) on the engine
  snapshot of the quote; after the commit `await subscriptions.request_sync(s, subscription_id)`;
- `subscriptions.check_can_buy_in(session, account, sales, new=...)`: ban, open sales and
  consent (`Forbidden`, `SalesClosed`, `TermsRequired`);
- `customers.customer_in(session, account)`, `legal.current_in(session)`: the customer and the
  current documents (`Payment.terms`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .catalog import StandaloneCatalog, StoredQuote
from .common import COMMERCE_KEY, Store, StoreNotConfigured
from .customers import StandaloneCustomers
from .legal import StandaloneLegal
from .promos import StandalonePromos
from .storefront import StandaloneStorefront
from .subscriptions import StandaloneSubscriptions

if TYPE_CHECKING:
    from ..context import StandaloneContext

__all__ = [
    "COMMERCE_KEY",
    "StandaloneCatalog",
    "StandaloneCustomers",
    "StandaloneLegal",
    "StandalonePromos",
    "StandaloneStorefront",
    "StandaloneSubscriptions",
    "StoreNotConfigured",
    "StoredQuote",
    "make",
]


def make(
    ctx: StandaloneContext,
) -> tuple[
    StandaloneCustomers,
    StandaloneCatalog,
    StandaloneSubscriptions,
    StandalonePromos,
    StandaloneStorefront,
    StandaloneLegal,
]:
    """The store ports of one installation, sharing one engine helper."""
    store = Store(ctx)
    legal = StandaloneLegal(store)
    customers = StandaloneCustomers(store, legal)
    catalog = StandaloneCatalog(store, customers)
    subscriptions = StandaloneSubscriptions(store, customers, legal, catalog)
    catalog.subscriptions = subscriptions
    promos = StandalonePromos(store, subscriptions)
    storefront = StandaloneStorefront(store, legal, catalog)
    return customers, catalog, subscriptions, promos, storefront, legal
