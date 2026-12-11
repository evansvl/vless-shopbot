"""`Promos` of standalone: codes of `v5_settings["discounts"]` (plan 3.3; spec 3.3, 4.4, 4.5).

The engine checks a code (`Commerce._promo`: archive, dates, audience, per-account and total
limits) and remembers a percent or ruble code in `v5_accounts.pending_promo` for the next order
(`Promos.activate_in_transaction`). A free-days code is granted by the engine's own
`Promos.claim`, as in the running bot: segment, `PromoClaim` (one per account and code), gift
terms and the provisioning job the production worker verifies.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import select

from vless_shopbot_core.errors import DomainError, InvalidInput
from vless_shopbot_core.models import Promo, SalesStatus, ShopScope, Subscription
from vless_shopbot_infrastructure.db import Account, PromoClaim, Setting
from vless_shopbot_infrastructure.promos import Promos as EnginePromos

from .catalog import engine_error
from .common import Store, kop

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from .subscriptions import StandaloneSubscriptions

__all__ = ["StandalonePromos", "promo_of"]

_REWARD = {"percent": "percent", "fixed_rub": "fixed", "free_days": "free_days"}


class StandalonePromos:
    """Promo codes of the installation (port `Promos`)."""

    def __init__(self, store: Store, subscriptions: StandaloneSubscriptions):
        self.store = store
        self.subscriptions = subscriptions

    async def active(self, s: ShopScope, customer_id: str) -> Promo | None:
        """The remembered code that the next payment still may use (spec 3.3)."""
        self.store.check(s)

        def work(session: Session) -> Promo | None:
            account = self.store.account_in(session, customer_id)
            pending = account.pending_promo or {}
            if not pending.get("code"):
                return None
            try:
                terms = self.store.engine._promo(session, account.id, pending["code"], None)
            except DomainError:
                return None
            return promo_of(terms)

        return await self.store.run(work)

    async def activate(self, s: ShopScope, customer_id: str, code: str) -> Promo:
        """Checks the code; a percent or ruble code is remembered (spec 4.5). Bad: `InvalidInput`."""
        self.store.check(s)

        def work(session: Session) -> Promo:
            account = self.store.account_in(session, customer_id, lock=True)
            normalized = code.strip().upper()
            terms = self._check_in(session, account, normalized, None)
            if terms.get("reward_type") == "free_days":
                return promo_of(terms)
            pending = account.pending_promo or {}
            if pending.get("code") and pending["code"] != normalized:
                account.pending_promo = None  # a new code replaces the remembered one (spec 4.5)
            try:
                EnginePromos(self.store.engine).activate_in_transaction(
                    session, account, normalized
                )
            except DomainError as error:
                raise InvalidInput(error.message, code=error.code) from None
            return promo_of(terms)

        return await self.store.run(work)

    async def apply_days(
        self,
        s: ShopScope,
        customer_id: str,
        code: str,
        subscription_id: str | None,
        request_key: str,
    ) -> Subscription:
        """Adds the code's days to the subscription, or without one creates it on the code's
        tariff when the shop sells (spec 4.4). Used or not a free-days code: `InvalidInput`.

        As the running bot does it: the code becomes the customer's pending code and the
        engine's `Promos.claim` grants the days (segment, `PromoClaim`, gift terms and the
        provisioning job the production worker verifies), under the lock of the code's row.
        """
        self.store.check(s)
        sales = await self.store.ctx.port("storefront").status(s)
        sub_id = await self.store.call(
            self._apply_days, customer_id, code.strip().upper(), subscription_id, request_key, sales
        )
        await self.subscriptions.request_sync(s, sub_id)
        return await self.subscriptions._view(customer_id, sub_id)

    def _apply_days(
        self,
        customer_id: str,
        code: str,
        subscription_id: str | None,
        request_key: str,
        sales: SalesStatus,
    ) -> str:
        subs = self.subscriptions
        kept = None
        with subs._customer_lock(customer_id):
            with self.store.ctx.transaction() as session:
                account = self.store.account_in(session, customer_id, lock=True)
                if subscription_id is not None:
                    subs.row_in(session, account, subscription_id)  # foreign: `NotFound`
                done = self.store.recorded_in(session, "apply_days", request_key, customer_id)
                if done is not None:
                    # The key names the engine's claim id (the activation id), recorded with
                    # the activation before the claim: a repeat after a lost answer finds it.
                    claim = session.get(PromoClaim, done.get("claim_id"))
                    if claim is not None:
                        return claim.result["subscription_id"]
                else:
                    kept = self._prepare_in(session, account, code, sales)
                    claim_id = (account.pending_promo or {}).get("id")
                    self.store.record_in(
                        session,
                        "apply_days",
                        request_key,
                        customer_id,
                        {"claim_id": claim_id, "kept": kept},
                    )
            if done is not None:
                kept = done.get("kept")
            try:
                result = EnginePromos(self.store.engine).claim(
                    int(customer_id), code, subscription_id
                )
            except DomainError as error:
                with self.store.ctx.transaction() as session:  # a refusal is not remembered
                    self.store.forget_in(session, "apply_days", request_key)
                    self._restore_in(session, customer_id, code, kept)
                if error.code.startswith("promo_"):  # the code is used up, gone or not for this
                    raise InvalidInput(error.message, code=error.code) from None
                raise engine_error(error) from None
            if kept:
                with self.store.ctx.transaction() as session:
                    self._restore_in(session, customer_id, code, kept)
            return result["subscription_id"]

    def _restore_in(self, session: Session, customer_id: str, code: str, kept: dict | None) -> None:
        """Gives back the discount code the free-days claim had to displace (spec 4.5).

        The engine claims only the account's pending code, so a remembered percent or ruble
        code steps aside for the claim and returns afterwards: free days never cost it.
        """
        if not kept:
            return
        account = self.store.account_in(session, customer_id, lock=True)
        if account.pending_promo is None or account.pending_promo.get("code") == code:
            account.pending_promo = kept

    def _prepare_in(
        self, session: Session, account: Account, code: str, sales: SalesStatus
    ) -> dict | None:
        """The checks before a claim and the code as the customer's pending code.

        Returns the remembered discount code it displaced, to be given back after the claim.
        """
        subs = self.subscriptions
        session.scalar(select(Setting).where(Setting.key == "discounts").with_for_update())
        target = subs.own_in(session, account)
        terms = self._check_in(session, account, code, "renew" if target else "purchase")
        days = terms.get("reward_days")
        if terms.get("reward_type") != "free_days" or not isinstance(days, int):
            raise InvalidInput("Этот промокод не даёт дней.", code="promo_not_days")
        if target is None:
            subs.check_can_buy_in(session, account, sales, new=True)
        kept = None
        if (account.pending_promo or {}).get("code") != code:
            kept, account.pending_promo = account.pending_promo, None
            try:
                EnginePromos(self.store.engine).activate_in_transaction(session, account, code)
            except DomainError as error:
                raise InvalidInput(error.message, code=error.code) from None
        return kept

    # Internals

    def _check_in(self, session: Session, account: Account, code: str, action: str | None) -> dict:
        """The engine's checks of a code; every refusal is `InvalidInput` (spec 4.5)."""
        try:
            terms = self.store.engine._promo(session, account.id, code, action)
        except DomainError as error:
            raise InvalidInput(error.message, code=error.code) from None
        if session.scalar(
            select(PromoClaim.id).where(
                PromoClaim.account_id == account.id, PromoClaim.code == code
            )
        ):
            raise InvalidInput("Этот промокод уже применён.", code="promo_used")
        return terms


def promo_of(terms: dict) -> Promo:
    """The core `Promo` of an engine code."""
    reward = _REWARD.get(terms.get("reward_type", "percent"), "percent")
    percent = Decimal(str(terms.get("percent") or "0"))
    ends_at = terms.get("ends_at")
    return Promo(
        code=terms["code"],
        reward_type=reward,  # type: ignore[arg-type]
        audience=terms.get("audience", "all"),
        percent=int(percent) if reward == "percent" else None,
        amount_kop=kop(terms["amount_rub"]) if reward == "fixed" else None,
        reward_days=terms.get("reward_days") if reward == "free_days" else None,
        ends_at=datetime.fromisoformat(ends_at.replace("Z", "+00:00")) if ends_at else None,
        tariff_id=terms.get("product_id") if reward == "free_days" else None,
    )
