"""`Subscriptions` of standalone: `v5_subscriptions` with their `v5_segments` (plan 3.3, spec 4.4).

A customer may have several subscriptions, numbered by `seq` from the customer's counter
(shop_0028, spec 5.4 item 2). Paid orders change the term,
tariff and devices only through the engine's fulfilment (`Commerce._fulfill`, row 2.3). The trial
is the engine's owner grant (`AdminOperations.grant`, as `shop_bot/port/trials.py`), free days its
gift claim (`Promos.claim`): segments, markers and provisioning jobs are the engine's own, which
the production worker verifies before it creates or extends the panel user.

After a change is committed the port asks `PanelBackend.request_sync` (row 2.4); while the
engine's job for the current version is queued that changes nothing.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from sqlalchemy import select, text

from vless_shopbot_core.consent import needs_consent
from vless_shopbot_core.errors import (
    Conflict,
    DomainError,
    Forbidden,
    NotFound,
    SalesClosed,
    TermsRequired,
)
from vless_shopbot_core.models import (
    ClaimResult,
    ConnectionInfo,
    ProfileStats,
    Retention,
    Rotation,
    SalesStatus,
    ShopScope,
    Subscription,
)
from vless_shopbot_core.settings import ShopSettings
from vless_shopbot_infrastructure.db import Account, Payment, Product, Segment, Setting
from vless_shopbot_infrastructure.db import Subscription as SubscriptionRow

from .catalog import engine_error
from .common import Store, digest, kop

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from .catalog import StandaloneCatalog
    from .customers import StandaloneCustomers
    from .legal import StandaloneLegal

__all__ = ["StandaloneSubscriptions"]


class StandaloneSubscriptions:
    """Subscriptions of the installation's customers (port `Subscriptions`)."""

    def __init__(
        self,
        store: Store,
        customers: StandaloneCustomers,
        legal: StandaloneLegal,
        catalog: StandaloneCatalog,
    ):
        self.store = store
        self.customers = customers
        self.legal = legal
        self.catalog = catalog

    async def list(self, s: ShopScope, customer_id: str) -> list[Subscription]:
        """The customer's subscriptions by number (spec 8.3 «Мои подписки (N)»)."""
        self.store.check(s)

        def work(session: Session) -> list[Subscription]:
            account = self.store.account_in(session, customer_id)
            return [self.view_in(session, sub) for sub in self.all_in(session, account)]

        return await self.store.run(work)

    async def get(
        self, s: ShopScope, customer_id: str, subscription_id: str
    ) -> Subscription | None:
        """The customer's subscription; foreign or missing is None (spec 8.2)."""
        try:
            self.store.check(s)

            def work(session: Session) -> Subscription:
                account = self.store.account_in(session, customer_id)
                return self.view_in(session, self.row_in(session, account, subscription_id))

            return await self.store.run(work)
        except NotFound:
            return None

    async def connection(
        self, s: ShopScope, customer_id: str, subscription_id: str
    ) -> ConnectionInfo:
        """The link the panel issued, while it is an https link; else None (spec 4.12).

        None too while the engine holds the subscription for panel deletion or keeps it in its
        archive: its dashboard drops that link and `connection_instructions` refuses it.
        """
        from vless_shopbot_infrastructure.retention import fenced_in

        self.store.check(s)

        def work(session: Session) -> ConnectionInfo:
            account = self.store.account_in(session, customer_id)
            sub = self.row_in(session, account, subscription_id)
            url = sub.connection_url if (sub.connection_url or "").startswith("https://") else None
            if url is not None and fenced_in(session, sub, include_legacy=False):
                url = None
            if url is not None and rotation_in(session, sub) != "none":
                url = None  # the link is being replaced: the old one is revoked (row 3.8)
            return ConnectionInfo(subscription_id=sub.id, url=url)

        return await self.store.run(work)

    async def start_trial(self, s: ShopScope, customer_id: str, request_key: str) -> Subscription:
        """One trial per customer: off `trial_disabled`, taken `trial_used` (spec 4.4).

        As the running bot grants it (`shop_bot/port/trials.py`): the engine's owner grant
        (`AdminOperations.grant` by the owner, key `trial:<account>`), whose segment, marker and
        provisioning job the production worker verifies before it creates the panel user.
        """
        self.store.check(s)
        settings = await self.store.settings()
        sales = await self.store.ctx.port("storefront").status(s)
        sub_id = await self.store.call(self._start_trial, customer_id, request_key, settings, sales)
        await self.request_sync(s, sub_id)
        return await self._view(customer_id, sub_id)

    def _start_trial(
        self, customer_id: str, request_key: str, settings: ShopSettings, sales: SalesStatus
    ) -> str:
        with self._customer_lock(customer_id):
            return self._start_trial_locked(customer_id, request_key, settings, sales)

    def _start_trial_locked(
        self, customer_id: str, request_key: str, settings: ShopSettings, sales: SalesStatus
    ) -> str:
        from vless_shopbot_infrastructure.admin_operations import AdminOperations

        engine = self.store.engine
        with self.store.ctx.transaction() as session:
            account = self.store.account_in(session, customer_id, lock=True)
            if self.store.recorded_in(session, "start_trial", request_key, customer_id) is not None:
                return self._own_id(session, account)
            if settings.trial.days <= 0:
                raise Conflict("Пробный период выключен.", "trial_disabled")
            self.check_can_buy_in(session, account, sales, new=True)
            if not self.trial_allowed_in(session, account):
                raise Conflict("Пробный период уже использован.", "trial_used")
            product = self.trial_product_in(session, settings)
            if product is None:
                raise Conflict("Пробный период пока недоступен.", "trial_disabled")
            terms = {
                "product_id": product.id,
                "devices": product.included_devices,
                "days": settings.trial.days,
            }
            account_id = account.id
        owner = self.store.owner_account_id()

        def eligible(session: Session, account: Account) -> None:
            # In the grant's own transaction, as `port/trials.claim`'s check.
            if not self.trial_allowed_in(session, account):
                raise Conflict("Пробный период уже использован.", "trial_used")
            session.add(Setting(key="trial:" + str(account.id), value=terms))
            self.store.record_in(session, "start_trial", request_key, customer_id, {})

        try:
            result = AdminOperations(engine, engine.public_settings).grant(
                owner,
                account_id,
                terms["product_id"],
                terms["days"],
                "trial:" + str(account_id),
                "Пробный период по настройкам сервиса",
                confirmed=True,
                devices=terms["devices"],
                require_fresh_mfa=False,
                before_grant=eligible,
            )
        except DomainError as error:
            raise engine_error(error) from None
        return result["subscription_id"]

    @contextmanager
    def _customer_lock(self, customer_id: str) -> Iterator[None]:
        """A session lock of the customer's grants on its own connection, held across the
        engine's transactions: two trial requests at once give one trial and one refusal."""
        key = {"key": f"store:grant:{customer_id}"}
        with self.store.ctx.db.engine.connect() as connection:
            connection.execute(text("SELECT pg_advisory_lock(hashtextextended(:key, 0))"), key)
            connection.commit()
            try:
                yield
            finally:
                connection.execute(
                    text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), key
                )
                connection.commit()

    def _own_id(self, session: Session, account: Account) -> str:
        sub = self.own_in(session, account)
        if sub is None:
            raise NotFound()
        return sub.id

    async def request_new_link(
        self, s: ShopScope, customer_id: str, subscription_id: str, request_key: str
    ) -> None:
        """«Сбросить ссылку» (spec 4.4) as the cabinet does it: the engine queues its
        `credential_rotate` job (`CustomerOperations.rotate_credentials`), which revokes the link
        in the panel and stores the new one. A subscription the panel does not know yet has no
        link to revoke: its provisioning issues the first one, so only a sync is asked."""
        self.store.check(s)

        def bound(session: Session) -> bool:
            from vless_shopbot_infrastructure.retention import assert_mutation_allowed_in

            account = self.store.account_in(session, customer_id)
            sub = self.row_in(session, account, subscription_id)
            try:
                # A held subscription gets no new link, bound to the panel or not (row 3.8).
                assert_mutation_allowed_in(session, sub, include_legacy=False)
            except DomainError as error:
                raise engine_error(error) from None
            return sub.panel_user_id is not None or sub.panel_uuid is not None

        if not await self.store.run(bound):
            await self.request_sync(s, subscription_id)
            return
        from vless_shopbot_infrastructure.customer_operations import CustomerOperations

        operations = CustomerOperations(self.store.engine)
        key = "tg-link:" + digest(request_key)  # the engine accepts [A-Za-z0-9_.:-]{1,128}
        try:
            await self.store.call(
                operations.rotate_credentials,
                int(customer_id),
                subscription_id,
                key,
                confirmed=True,
            )
        except DomainError as error:
            if error.code == "credential_rotation_pending":
                return  # a new link is already on its way
            raise engine_error(error) from None

    async def claim(
        self, s: ShopScope, customer_id: str, old_link: str, request_key: str
    ) -> ClaimResult:
        """Standalone has no imported subscriptions to claim: no capability `claim` (spec 4.10)."""
        self.store.check(s)
        raise Forbidden("Привязка старой подписки здесь недоступна.", code="claim_unavailable")

    async def profile(self, s: ShopScope, customer_id: str) -> ProfileStats:
        """Subscriptions and paid money of the customer (spec 3.3 payments.payer_tg_user_id)."""
        self.store.check(s)

        def work(session: Session) -> ProfileStats:
            from shop_bot.port.models import Checkout

            account = self.store.account_in(session, customer_id)
            spent_kop = spent_stars = 0
            rows = session.execute(
                select(
                    Payment.amount,
                    Payment.currency,
                    Checkout.provider_currency,
                    Checkout.provider_amount,
                )
                .outerjoin(Checkout, Checkout.id == Payment.order_id)
                .where(Payment.account_id == account.id, Payment.status == "paid")
            )
            for amount, currency, provider_currency, provider_amount in rows:
                if provider_currency == "XTR":
                    spent_stars += int(provider_amount or 0)
                elif currency == "RUB":
                    spent_kop += kop(amount)
            return ProfileStats(
                subscriptions=len(self.all_in(session, account)),
                spent_kop=spent_kop,
                spent_stars=spent_stars,
                since=account.created_at,
            )

        return await self.store.run(work)

    # Helpers for the other store ports and for payments (row 2.3)

    async def request_sync(self, s: ShopScope, subscription_id: str) -> None:
        """Asks `PanelBackend` to sync the subscription; call it after the change committed."""
        await self.store.ctx.port("panel").request_sync(s, subscription_id)

    def all_in(self, session: Session, account: Account) -> list[SubscriptionRow]:
        """The customer's subscriptions by `seq`, without retired local fixtures."""
        from vless_shopbot_infrastructure.subscription_archive import is_retired_local_fixture

        query = (
            select(SubscriptionRow)
            .where(SubscriptionRow.account_id == account.id)
            .order_by(SubscriptionRow.seq)
        )
        return [sub for sub in session.scalars(query) if not is_retired_local_fixture(sub)]

    def own_in(
        self, session: Session, account: Account, lock: bool = False
    ) -> SubscriptionRow | None:
        """The customer's first subscription (the lowest `seq`), or None without any."""
        from vless_shopbot_infrastructure.subscription_archive import is_retired_local_fixture

        query = (
            select(SubscriptionRow)
            .where(SubscriptionRow.account_id == account.id)
            .order_by(SubscriptionRow.seq)
            .limit(1)
        )
        sub = session.scalar(query.with_for_update() if lock else query)
        return None if sub is None or is_retired_local_fixture(sub) else sub

    def row_in(
        self, session: Session, account: Account, subscription_id: str, lock: bool = False
    ) -> SubscriptionRow:
        """The account's subscription row; foreign or missing: `NotFound`."""
        try:
            return self.store.engine._sub(session, account.id, subscription_id, lock)
        except DomainError as error:
            if error.code == "not_found":
                raise NotFound() from None
            raise

    def view_in(self, session: Session, sub: SubscriptionRow) -> Subscription:
        """The core `Subscription` of a row, active while `expires_at` is ahead (spec 4.4)."""
        product = session.get(Product, sub.product_id) if sub.product_id else None
        segments = list(
            session.scalars(
                select(Segment)
                .where(Segment.subscription_id == sub.id, Segment.kind != "refunded")
                .order_by(Segment.starts_at)
            )
        )
        started = segments[0].starts_at if segments else None
        expires = sub.expires_at or started or self.store.now()
        limit = sub.devices_limit or 0
        included = product.included_devices if product else 0
        return Subscription(
            id=sub.id,
            seq=sub.seq,
            status="active" if expires > self.store.now() else "expired",
            is_trial=self._is_trial_in(session, sub, segments),
            started_at=started or expires,
            expires_at=expires,
            tariff_id=product.id if product else None,
            tariff_title=product.name if product else None,
            device_limit=limit,
            extra_devices=max(0, limit - included) if limit else 0,
            link_pending=sub.connection_url is None,
            # The engine's default name means none was given (row 3.3: «Подписка #N»).
            name=sub.name if sub.name and sub.name != "Моя подписка" else None,
            retention=retention_in(session, sub),
            rotation=rotation_in(session, sub),
        )

    def trial_allowed_in(self, session: Session, account: Account) -> bool:
        """No subscription and no trial taken in this bot (spec 4.4)."""
        if self.own_in(session, account) is not None:
            return False
        return self.customers.trial_used_at_in(session, account) is None

    def trial_product_in(self, session: Session, settings: ShopSettings) -> Product | None:
        """The trial tariff as the running bot picks it (`shop_bot/port/trials.py`): any
        available product with a panel squad, lowest `tier_level`, then id.

        Spec 4.4 (only tariffs shown in the bot, by `sort_order`) comes with the core in stage 3.
        """
        return session.scalar(
            select(Product)
            .where(Product.available.is_(True), Product.internal_squad_uuid.is_not(None))
            .order_by(Product.tier_level, Product.id)
            .limit(1)
        )

    def check_can_buy_in(
        self, session: Session, account: Account, sales: SalesStatus, *, new: bool
    ) -> None:
        """Ban, open sales and consent before a trial, a code or an order (spec 4.4, 8.6)."""
        if self.store.banned_at_in(session, account) is not None:
            raise Forbidden("Доступ ограничен администратором.", code="banned")
        if not (sales.can_sell_new if new else sales.can_renew):
            raise SalesClosed(sales.reasons)
        docs = self.legal.current_in(session)
        # Without its own documents the installation sells without consent (owner, 1.12.2026).
        if docs is not None and needs_consent(self.customers.customer_in(session, account), docs):
            raise TermsRequired()

    # Internals

    async def _view(self, customer_id: str, subscription_id: str) -> Subscription:
        def work(session: Session) -> Subscription:
            account = self.store.account_in(session, customer_id)
            return self.view_in(session, self.row_in(session, account, subscription_id))

        return await self.store.run(work)

    def _is_trial_in(self, session: Session, sub: SubscriptionRow, segments: list[Segment]) -> bool:
        if not segments:
            return False
        if all((s.price_basis or {}).get("origin") == "trial" for s in segments):
            return True
        marker = session.get(Setting, "trial:" + str(sub.account_id))
        return marker is not None and all(s.kind == "owner_gift" for s in segments)


RETENTION_PHASES = ("pending", "in_flight", "review", "archived")
"""Engine retention phases the core knows by name; "unknown" and the rest read as review."""


def retention_in(session: Session, sub: SubscriptionRow) -> Retention:
    """`Subscription.retention` from the engine (row 3.8): held exactly when
    `fenced_in(include_legacy=False)` holds; an unreadable record is a review."""
    from vless_shopbot_infrastructure.retention import state_in as retention_state_in
    from vless_shopbot_infrastructure.subscription_archive import (
        is_retired_local_fixture,
    )
    from vless_shopbot_infrastructure.subscription_archive import (
        state_in as archive_state_in,
    )

    if is_retired_local_fixture(sub):
        return "review"
    try:
        if archive_state_in(session, sub) is not None:
            return "archived"
        state = retention_state_in(session, sub)
    except DomainError:
        return "review"
    if state is None or state.phase == "canceled":
        return "none"
    return state.phase if state.phase in RETENTION_PHASES else "review"  # type: ignore[return-value]


def rotation_in(session: Session, sub: SubscriptionRow) -> Rotation:
    """`Subscription.rotation` from the newest open `credential_rotate` job (row 3.8)."""
    from vless_shopbot_infrastructure.commerce import credential_rotation_state_in

    state = credential_rotation_state_in(session, sub.id)
    if state in ("pending", "in_flight"):
        return "pending"
    return "review" if state == "review" else "none"
