from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from pydantic import ValidationError
from shop_bot.integrations.payments import PROVIDERS
from sqlalchemy import func, select
from vless_shopbot_core.errors import DomainError, missing
from vless_shopbot_core.pricing import money
from vless_shopbot_core.refunds import VerifiedEntitlementUsage, decide_refund, paid_entitlement_matches

from . import panel_entitlements
from .db import (
    Alias,
    Audit,
    Job,
    Ledger,
    Order,
    Payment,
    PromoUse,
    Quote,
    Refund,
    RefundReview,
    Segment,
    Setting,
    Settlement,
    Subscription,
    now,
    uid,
)


@dataclass(frozen=True)
class VerifiedPayment:
    provider: str
    provider_id: str
    terminal: str
    environment: str
    order_id: str
    amount: Decimal
    currency: str
    paid_at: datetime
    fee: Decimal | None = None
    fee_currency: str | None = None
    net_usdt: Decimal | None = None
    settled_at: datetime | None = None


class Billing:
    def __init__(self, commerce, terminal, environment, *, provider=None):
        self.commerce, self.db = commerce, commerce.db
        if provider is not None and provider not in PROVIDERS:
            raise DomainError("payment_provider_unsupported", "Способ оплаты недоступен.", 400)
        self.provider = provider
        self.terminal, self.environment = terminal, environment
        self.runtime_policy = getattr(commerce, "runtime_policy", None)
        if environment in {"live", "scoped_live"}:
            if not self.runtime_policy or not (
                self.runtime_policy.production
                or environment == "scoped_live"
                and self.runtime_policy.scoped_payments
            ):
                raise DomainError(
                    "production_admission_denied", "Допуск платежного окружения не подтверждён.", 503
                )
            self.runtime_policy.require()

    @property
    def real_payments(self):
        return self.environment in {"live", "scoped_live"}

    def accept(self, fact):
        if fact.provider not in PROVIDERS or self.provider is not None and fact.provider != self.provider:
            raise DomainError("payment_provider_unsupported", "Способ оплаты недоступен.", 400)
        if self.real_payments:
            self.runtime_policy.require("financial_apply")
        if fact.terminal != self.terminal or fact.environment != self.environment:
            raise DomainError("payment_context_mismatch", "Параметры платежа не совпадают.", 400)
        if not fact.amount.is_finite() or fact.amount <= 0:
            raise DomainError("payment_amount_invalid", "Некорректная сумма платежа.", 400)
        with self.db.transaction() as s:
            for _ in range(3):
                with s.begin_nested() as attempt:
                    initial = s.get(Order, fact.order_id, populate_existing=True)
                    if not initial:
                        raise missing()
                    owner = initial.account_id
                    referrer = self.commerce._account(s, owner, customer=False).referrer_id
                    locked = self.commerce._lock_accounts_in(s, [owner, referrer])
                    a = self.commerce._account(s, locked[owner], customer=False)
                    if a.referrer_id == locked.get(referrer):
                        break
                    if locked[owner] == owner:
                        raise missing()
                    # The verified merge may select a canonical owner with its own referrer.
                    # Release this account set and lock the complete new set in sorted order.
                    attempt.rollback()
            else:
                raise missing()
            o = s.scalar(
                select(Order)
                .where(Order.id == fact.order_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if not o or o.account_id != a.id or a.referrer_id != locked.get(referrer):
                raise missing()
            if self.environment == "scoped_live":
                self.runtime_policy.require_order_in(s, o, provider_id=fact.provider_id)
            if self.real_payments:
                self.runtime_policy.require_current(s, "financial_apply")
            if o.amount != fact.amount or o.currency != fact.currency or o.environment != fact.environment:
                raise DomainError(
                    "payment_amount_mismatch", "Сумма или валюта платежа не совпадает с заказом.", 400
                )
            if hasattr(self.commerce, "validate_payment_in"):
                self.commerce.validate_payment_in(s, o, fact)
            prior = s.scalar(
                select(Payment).where(
                    Payment.provider == fact.provider,
                    Payment.terminal == fact.terminal,
                    Payment.environment == fact.environment,
                    Payment.provider_id == fact.provider_id,
                )
            )
            if prior:
                if prior.order_id != o.id:
                    raise DomainError("payment_association_mismatch", "Платёж связан с другим заказом.", 400)
                self._settlement_snapshot(s, prior, fact)
                if self._legacy_recovery_in(s, o, prior):
                    self.commerce._fulfill(s, a, o, s.get(Quote, o.quote_id), prior.id)
                return self.commerce._order_dto(o)
            duplicate_order_payment = s.scalar(select(Payment).where(Payment.order_id == o.id))
            pid = uid()
            payment = Payment(
                id=pid,
                provider=fact.provider,
                provider_id=fact.provider_id,
                terminal=fact.terminal,
                environment=fact.environment,
                order_id=o.id,
                account_id=a.id,
                original_account_id=a.id,
                amount=fact.amount,
                currency=fact.currency,
                paid_at=fact.paid_at,
            )
            s.add(payment)
            s.flush()
            self._settlement_snapshot(s, payment, fact)
            if duplicate_order_payment:
                o.status = "reconciliation_required"
            else:
                self.commerce._fulfill(s, a, o, s.get(Quote, o.quote_id), pid)
            return self.commerce._order_dto(o)

    def _legacy_recovery_in(self, session, order, payment=None):
        """Only a still-reserved own migration grant may recover an accepted payment."""
        if (
            self.environment != "live"
            or order is None
            or order.environment != "live"
            or order.status != "reconciliation_required"
            or order.fulfilled_at is not None
        ):
            return False
        quote = session.get(Quote, order.quote_id, populate_existing=True)
        use = session.get(PromoUse, order.id, populate_existing=True)
        if (
            quote is None
            or quote.account_id != order.account_id
            or use is None
            or use.state != "reserved"
            or use.account_id != order.account_id
        ):
            return False
        from .promos import LegacyPromoGrantContext

        try:
            context = LegacyPromoGrantContext.model_validate(quote.snapshot.get("legacy_promo_grant"))
        except (ValidationError, ValueError, TypeError):
            return False
        if (
            context.scope_id != self.runtime_policy.scope.scope_id
            or context.code != use.code
            or context.code != quote.snapshot.get("promo_code")
            or quote.snapshot.get("promo_activation_id") != context.grant_id
        ):
            return False
        source = int(context.source_account_id)
        alias = session.get(Alias, source, populate_existing=True) if source != order.account_id else None
        if source != order.account_id and (alias is None or alias.canonical_id != order.account_id):
            return False
        payments = list(session.scalars(select(Payment).where(Payment.order_id == order.id)))
        if len(payments) != 1 or payment is not None and payments[0].id != payment.id:
            return False
        payment = payments[0]
        return bool(
            payment.status == "paid"
            and payment.account_id == order.account_id
            and payment.provider in PROVIDERS
            and payment.terminal == self.terminal
            and payment.environment == "live"
            and payment.amount == order.amount
            and payment.currency == order.currency
            and session.scalar(select(Refund.id).where(Refund.payment_id == payment.id)) is None
            and self.commerce._paid_order_timing_in(session, order, quote, payment.id)
        )

    def _settlement_snapshot(self, s, p, fact):
        if self.real_payments:
            self.runtime_policy.require_current(s, "financial_apply")
        import hashlib

        fee_changed = fact.fee is not None and (p.fee != fact.fee or p.fee_currency != fact.fee_currency)
        net_changed = fact.net_usdt is not None and p.net_usdt != fact.net_usdt
        if not fee_changed and not net_changed:
            return
        if fact.fee is not None and (not fact.fee.is_finite() or not fact.fee_currency):
            raise DomainError("settlement_invalid", "Комиссия требует проверки.", 400)
        if fact.net_usdt is not None and not fact.net_usdt.is_finite():
            raise DomainError("settlement_invalid", "Зачисление требует проверки.", 400)
        if (
            fee_changed
            and p.fee is not None
            and p.fee_currency is not None
            and p.fee_currency != fact.fee_currency
        ):
            raise DomainError(
                "settlement_currency_changed", "Изменение валюты комиссии требует отдельной сверки."
            )
        key = (
            "snapshot:"
            + hashlib.sha256(f"{p.id}|{fact.fee}|{fact.fee_currency}|{fact.net_usdt}".encode()).hexdigest()
        )
        if s.scalar(select(Settlement).where(Settlement.operation_id == key)):
            # Replayed old snapshots cannot roll the current cumulative values backwards.
            return
        if fee_changed and p.fee is not None and p.fee_currency is None:
            s.add(
                Audit(
                    action="settlement_currency_verified",
                    target=p.id,
                    reason="Валюта комиссии подтверждена провайдером; прежняя сумма без валюты не вычитается.",
                    details={
                        "before": {"fee": str(p.fee), "fee_currency": None},
                        "after": {"fee": str(fact.fee), "fee_currency": fact.fee_currency},
                    },
                )
            )
        verified_fee_basis = p.fee if p.fee_currency is not None else None
        s.add(
            Settlement(
                payment_id=p.id,
                operation_id=key,
                fee=fact.fee - (verified_fee_basis or Decimal(0)) if fee_changed else None,
                fee_currency=fact.fee_currency if fee_changed else None,
                net_usdt=fact.net_usdt - (p.net_usdt or Decimal(0)) if net_changed else None,
                occurred_at=fact.settled_at or now(),
                time_source="provider_confirmed" if fact.settled_at else "received_at",
            )
        )
        if fee_changed:
            p.fee = fact.fee
            p.fee_currency = fact.fee_currency
        if net_changed:
            p.net_usdt = fact.net_usdt

    def _require_provider(self):
        if self.provider not in PROVIDERS:
            raise DomainError("payment_provider_required", "Укажите способ оплаты для сверки.", 400)

    def record_settlement(self, provider_id, operation_id, fee, fee_currency, net_usdt, occurred_at):
        self._require_provider()
        if (
            occurred_at.tzinfo is None
            or any(v is not None and not v.is_finite() for v in (fee, net_usdt))
            or (fee is not None and not fee_currency)
        ):
            raise DomainError("settlement_invalid", "Проверьте сумму, валюту и дату зачисления.", 400)
        with self.db.transaction() as s:
            p = s.scalar(
                select(Payment)
                .where(
                    Payment.provider == self.provider,
                    Payment.provider_id == provider_id,
                    Payment.terminal == self.terminal,
                    Payment.environment == self.environment,
                )
                .with_for_update()
            )
            if not p:
                raise missing()
            key = "settlement:" + p.id + ":" + operation_id
            existing = s.scalar(select(Settlement).where(Settlement.operation_id == key))
            if existing:
                if (existing.fee, existing.fee_currency, existing.net_usdt, existing.occurred_at) != (
                    fee,
                    fee_currency,
                    net_usdt,
                    occurred_at,
                ):
                    raise DomainError("settlement_conflict", "Зачисление требует сверки.")
                return {"status": "recorded"}
            if p.fee_currency and fee is not None and p.fee_currency != fee_currency:
                raise DomainError("settlement_currency_changed", "Валюта комиссии требует сверки.")
            if self.real_payments:
                self.runtime_policy.require_current(s, "financial_apply")
            s.add(
                Settlement(
                    payment_id=p.id,
                    operation_id=key,
                    fee=fee,
                    fee_currency=fee_currency,
                    net_usdt=net_usdt,
                    occurred_at=occurred_at,
                )
            )
            if fee is not None:
                p.fee = (p.fee or Decimal(0)) + fee
                p.fee_currency = fee_currency
            if net_usdt is not None:
                p.net_usdt = (p.net_usdt or Decimal(0)) + net_usdt
            return {"status": "recorded"}

    def refund(self, provider_id, operation_id, amount, occurred_at, *, usage=None, kind="refund"):
        self._require_provider()
        if kind not in {"refund", "chargeback"} or occurred_at.tzinfo is None:
            raise DomainError("refund_context_invalid", "Проверьте источник и дату возврата.", 400)
        with self.db.transaction() as s:
            hint = s.scalar(
                select(Payment).where(
                    Payment.provider == self.provider,
                    Payment.provider_id == provider_id,
                    Payment.terminal == self.terminal,
                    Payment.environment == self.environment,
                )
            )
            if not hint:
                raise missing()
            owner = hint.account_id
            reward_hint = s.scalar(select(Ledger).where(Ledger.operation == "referral_payment:" + hint.id))
            referrer = reward_hint.account_id if reward_hint else None
            locked = self.commerce._lock_accounts_in(s, [owner, referrer])
            p = s.scalar(
                select(Payment)
                .where(
                    Payment.provider == self.provider,
                    Payment.provider_id == provider_id,
                    Payment.terminal == self.terminal,
                    Payment.environment == self.environment,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if not p or p.account_id != locked[owner]:
                raise missing()
            reward = s.scalar(select(Ledger).where(Ledger.operation == "referral_payment:" + p.id))
            if reward and (referrer is None or reward.account_id != locked[referrer]):
                raise missing()
            key = "refund:" + p.id + ":" + operation_id
            existing = s.scalar(select(Refund).where(Refund.operation_id == key))
            if existing:
                if existing.amount != amount:
                    raise DomainError("refund_conflict", "Возврат требует сверки.")
                return {"status": "recorded"}
            total = s.scalar(
                select(func.coalesce(func.sum(Refund.amount), 0)).where(Refund.payment_id == p.id)
            )
            if not amount.is_finite() or amount <= 0 or total + amount > p.amount:
                raise DomainError("refund_amount_invalid", "Сумма возврата требует проверки.", 400)
            if self.real_payments:
                self.runtime_policy.require_current(s, "financial_apply")
            refund = Refund(payment_id=p.id, operation_id=key, amount=amount, occurred_at=occurred_at)
            s.add(refund)
            s.flush()
            p.status = "refunded" if total + amount == p.amount else "partially_refunded"
            o = s.get(Order, p.order_id)
            o.status = "refund_review"
            segment = s.scalar(select(Segment).where(Segment.order_id == o.id).with_for_update())
            decision = decide_refund(
                full=total == 0 and amount == p.amount,
                disputed=kind == "chargeback",
                evidence=usage,
                instant=now(),
                order_id=o.id,
                segment_id=segment.id if segment else None,
            )
            s.execute(select(func.pg_advisory_xact_lock(617045503)))
            policy = self.commerce._setting(
                s, "refund_policy", {"max_age_hours": 24, "max_traffic_bytes": 100_000_000}
            )
            if decision["action"] == "automatic_revocation" and (
                (now() - usage.started_at).total_seconds() > policy.get("max_age_hours", 24) * 3600
                or usage.traffic_bytes > policy.get("max_traffic_bytes", 100_000_000)
            ):
                decision = {"action": "manual_review", "reason": "configured_refund_threshold"}
            quote = s.get(Quote, o.quote_id)
            if decision["action"] == "automatic_revocation" and (
                not segment
                or segment.subscription_id != o.subscription_id
                or usage.started_at < segment.starts_at
                or not paid_entitlement_matches(segment, quote.snapshot)
            ):
                decision = {"action": "manual_review", "reason": "paid_entitlement_mapping_unverified"}
            sub = (
                s.scalar(select(Subscription).where(Subscription.id == o.subscription_id).with_for_update())
                if o.subscription_id
                else None
            )
            if self.real_payments:
                self.runtime_policy.require_current(s, "financial_apply")
            if sub and decision["action"] == "automatic_revocation":
                from .retention import fenced_in

                if fenced_in(s, sub):
                    decision = {"action": "manual_review", "reason": "retention_target_fenced"}
            if decision["action"] == "dispute_freeze" and sub:
                flag = s.get(Setting, "dispute:" + sub.id)
                value = {"enabled": True, "payment_id": p.id, "reason": "provider_chargeback"}
                if flag:
                    flag.value = value
                else:
                    s.add(Setting(key="dispute:" + sub.id, value=value))
            before_rights = {
                "expires_at": sub.expires_at.isoformat() if sub and sub.expires_at else None,
                "segment_ends_at": segment.ends_at.isoformat() if segment else None,
            }
            if decision["action"] == "automatic_revocation" and sub:
                prior_status = panel_entitlements.local_status(s, sub)
                segment.ends_at = max(segment.starts_at, now())
                segment.kind = "refunded"
                moment = now()
                remaining = panel_entitlements.remaining_segments(s, sub, moment)
                sub.expires_at = max(
                    (panel_entitlements.effective_end(s, sub, item) for item in remaining), default=moment
                )
                active = panel_entitlements.current_segment(s, sub, moment)
                if active:
                    sub.product_id, sub.devices_limit = active.product_id, active.devices
                sub.version += 1
                sub.status = "provisioning_pending" if active else "revocation_pending"
                payload = self.commerce._provision_payload(
                    s,
                    sub,
                    active.price_basis.get("panel_mappings", {}) if active else None,
                    prior_status=prior_status,
                    origin="refund",
                )
                payload["refunded_segment_id"] = segment.id
                if not active:
                    payload |= {
                        "panel_status": "DISABLED",
                        "desired_subscription_status": "revoked"
                        if prior_status in {"active", "expired"}
                        else prior_status,
                    }
                s.add(
                    Job(
                        key="refund-rights:" + key,
                        kind="provision",
                        account_id=sub.account_id,
                        payload=payload,
                    )
                )
            from .refund_reviews import segment_state

            usage_snapshot = (
                {
                    "source": usage.source,
                    "usable_at": usage.started_at.isoformat(),
                    "observed_at": usage.observed_at.isoformat(),
                    "traffic_bytes": usage.traffic_bytes,
                    "order_id": usage.order_id,
                    "segment_id": usage.segment_id,
                }
                if isinstance(usage, VerifiedEntitlementUsage)
                else None
            )
            if decision["action"] != "automatic_revocation":
                s.add(
                    RefundReview(
                        refund_id=refund.id,
                        payment_id=p.id,
                        segment_id=segment.id if segment else None,
                        state="dispute" if kind == "chargeback" else "pending",
                        evidence={
                            "reason": decision["reason"],
                            "kind": kind,
                            "operation_id": key,
                            "full_refund": total + amount == p.amount,
                            "usage": usage_snapshot,
                            "segment": segment_state(segment),
                            "thresholds": policy,
                        },
                    )
                )
            s.add(
                Audit(
                    action="refund_entitlement_decision",
                    target=p.id,
                    reason=decision["reason"],
                    details={
                        "operation_id": key,
                        "kind": kind,
                        "action": decision["action"],
                        "full_refund": total + amount == p.amount,
                        "subscription_id": sub.id if sub else None,
                        "before": before_rights,
                        "remaining_expires_at": sub.expires_at.isoformat()
                        if sub and sub.expires_at
                        else None,
                        "usage_source": usage.source if isinstance(usage, VerifiedEntitlementUsage) else None,
                        "automatic_recalculation": False,
                        "usage_snapshot": usage_snapshot,
                        "thresholds": policy,
                    },
                )
            )
            if reward:
                ref = self.commerce._account(s, reward.account_id, True, customer=False)
                if self.real_payments:
                    self.runtime_policy.require_current(s, "financial_apply")
                cumulative = money(reward.amount * (total + amount) / p.amount)
                reversed_before = s.scalar(
                    select(func.coalesce(func.sum(Ledger.amount), 0)).where(
                        Ledger.operation.like("reversal:" + p.id + ":%")
                    )
                )
                reverse = cumulative + reversed_before
                ref.bonus_balance -= reverse
                s.add(
                    Ledger(
                        account_id=ref.id, operation="reversal:" + p.id + ":" + operation_id, amount=-reverse
                    )
                )
            self.commerce._refund_referrals_in(s, o, p, operation_id, kind, amount)
            return {
                "status": "recorded",
                "entitlement_action": decision["action"],
                "reason": decision["reason"],
            }
