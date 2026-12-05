"""`Storefront` of standalone: whether the installation sells now (plan 3.3; spec 4.4, 8.5).

Reasons, in the order the owner fixes them: `no_brand` (settings `brand.name`), `maintenance`
(`v5_settings["maintenance"]`, the switch of the web admin), `no_tariff` (no available tariff with
a period), `no_payment_method` (no merchant method switched on and no stars). Token and panel are
not checked here: without them the bot does not run at all (`Runtime.configure`).

Documents (owner's decision of 1.12.2026): an installation without its own texts keeps selling as
before, without consent; the owner is warned by a record of the operations queue (`/operations`),
which closes by itself once the documents are configured. In hosted documents always exist and
their absence stops sales (spec 4.4).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from vless_shopbot_core.models import SalesStatus, ShopScope
from vless_shopbot_core.operations import OperationRecord
from vless_shopbot_core.settings import ShopSettings

from ..jobs import close_operation, put_operation
from .common import Store

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from .catalog import StandaloneCatalog
    from .legal import StandaloneLegal

__all__ = ["NO_DOCUMENTS", "StandaloneStorefront"]

NO_DOCUMENTS = OperationRecord(
    kind="checkout",
    id="legal:no-documents",
    state="review",
    created_at=datetime(2026, 12, 1, tzinfo=UTC),
    details=(("Причина", "не настроены соглашение и политика"),),
    hint=(
        "Бот продаёт без документов и без согласия пользователей. Заполните соглашение "
        "и политику в разделе документов веб-панели: запись закроется сама."
    ),
)
"""The warning of an installation that sells without documents (owner's decision 1.12.2026)."""


class StandaloneStorefront:
    """Sales status of the installation (port `Storefront`)."""

    def __init__(self, store: Store, legal: StandaloneLegal, catalog: StandaloneCatalog):
        self.store = store
        self.legal = legal
        self.catalog = catalog

    async def status(self, s: ShopScope) -> SalesStatus:
        self.store.check(s)
        settings = await self.store.settings()
        return await self.store.run(self.status_in, settings)

    def warn_without_documents_in(self, session: Session, missing: bool) -> None:
        """Opens or closes the operations record «sales without documents»."""
        if not missing:
            close_operation(session, NO_DOCUMENTS.kind, NO_DOCUMENTS.id)
            return
        put_operation(session, replace(NO_DOCUMENTS, created_at=self.store.now()))

    def status_in(self, session: Session, settings: ShopSettings) -> SalesStatus:
        reasons = []
        if not settings.brand.name.strip():
            reasons.append("no_brand")
        self.warn_without_documents_in(session, self.legal.current_in(session) is None)
        maintenance = self.store.setting_in(session, "maintenance", {})
        if isinstance(maintenance, dict) and maintenance.get("enabled"):
            reasons.append("maintenance")
        if not self.catalog.tariffs_in(session, settings):
            reasons.append("no_tariff")
        payments = settings.payments
        merchant_ok = any(payments.methods.values())
        stars_ok = payments.stars_enabled and payments.stars_rate is not None
        if not merchant_ok and not stars_ok:
            reasons.append("no_payment_method")
        selling = not reasons
        return SalesStatus(
            can_sell_new=selling,
            can_renew=selling,
            merchant_ok=merchant_ok,
            stars_ok=stars_ok,
            reasons=tuple(reasons),
        )
