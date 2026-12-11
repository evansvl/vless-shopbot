"""`SubscriptionExtrasSource` of standalone: what the subscription card shows beyond spec 3.3 (row 3.3).

The engine keeps the panel's last report of the subscription (`v11_panel_observations`, kind
`user`): used traffic, traffic limit and when the panel was read, as the old card's «Трафик»
lines. It is read from the database only: no panel call.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from vless_shopbot_core.errors import NotFound
from vless_shopbot_core.models import ShopScope, SubscriptionExtras
from vless_shopbot_infrastructure.db import PanelObservation
from vless_shopbot_infrastructure.db import Subscription as SubscriptionRow

from .common import Store

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from ..context import StandaloneContext

__all__ = ["StandaloneExtras", "make"]


class StandaloneExtras:
    """Port `SubscriptionExtrasSource` of the installation."""

    def __init__(self, store: Store):
        self.store = store

    async def subscription_extras(
        self, s: ShopScope, customer_id: str, subscription_id: str
    ) -> SubscriptionExtras:
        """The last panel report; a foreign id is `NotFound`."""
        self.store.check(s)

        def work(session: Session) -> SubscriptionExtras:
            account = self.store.account_in(session, customer_id)
            sub = session.scalar(
                select(SubscriptionRow).where(
                    SubscriptionRow.id == subscription_id,
                    SubscriptionRow.account_id == account.id,
                )
            )
            if sub is None:
                raise NotFound()
            report = session.scalar(
                select(PanelObservation)
                .where(PanelObservation.subscription_id == sub.id, PanelObservation.kind == "user")
                .order_by(PanelObservation.observed_at.desc())
                .limit(1)
            )
            return SubscriptionExtras(
                observed_at=report.observed_at if report else None,
                traffic_bytes=report.traffic_bytes if report else None,
                traffic_limit_bytes=report.traffic_limit_bytes if report else None,
            )

        return await self.store.run(work)


def make(ctx: StandaloneContext) -> StandaloneExtras:
    return StandaloneExtras(Store(ctx))
