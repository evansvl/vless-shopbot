"""Fake payments, merchant gateway and main balance.

Every money decision comes from `vless_shopbot_core.money`: topups and their «top up and pay»
(`balance`), bonus reserves and their lifecycle (`bonuses`), referral accruals, reversals and
restores (`referrals`). The fake only stores the rows those functions return, keeps
`payment_refund_events` and passes the result on, as an implementation does in one transaction.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Literal

from ...errors import Conflict, DomainError, InvalidInput, NotFound, Stale
from ...models import (
    BalanceAccount,
    InvoiceState,
    LedgerPage,
    MerchantMethod,
    MessageRef,
    Payment,
    PaymentCheck,
    PaymentFact,
    PaymentRequest,
    PaymentStatus,
    Quote,
    Settlement,
    ShopScope,
    TopupRequest,
)
from ...money.balance import (
    BalancePayment,
    RefundEvent,
    Requote,
    ThenPay,
    ThenPaySnapshot,
    TopupPayment,
    balance_refund,
    charge_order,
    dispute_won,
    history_page,
    owner_adjustment,
    plan_topup,
    refund_status,
    refund_totals,
    settle_topup,
    superseded_then_pay,
    topup_reversal,
)
from ...money.bonuses import check_transition, on_transition, reserve
from ...money.referrals import (
    WON_SUFFIX,
    accrue,
    active_levels,
    dispute_ref,
    is_external,
    referral_chain,
    restore_after_dispute,
    reverse,
)
from ...money.review import ManualReview
from ...money.stars import INVOICE_CLAIM_TTL, check_invoice_stars
from ...operations import OperationRecord
from ..data import MERCHANT_METHODS, MERCHANT_MIN_KOP, PAY_URL
from .shop import ORDER_KINDS
from .state import PaymentRow, ShopState
from .subscriptions import SubscriptionPorts

STARS_TTL = timedelta(minutes=60)
INVOICE_TTL = timedelta(hours=1)
REUSE_WINDOW = timedelta(minutes=15)

KINDS = ORDER_KINDS
ProviderEvent = Literal["refund", "dispute", "dispute_won"]


class PaymentPorts(SubscriptionPorts):
    def _order(self, shop: ShopState, customer_id: str, quote_id: str) -> Quote:
        """The customer's own quote that is still valid, checked like a purchase (spec 4.4, 4.5)."""
        customer = self._customer(shop, customer_id)
        row = shop.quotes.get(quote_id)
        if row is None or row[0] != customer_id:
            raise NotFound("Расчёт не найден.")
        quote = row[1]
        if quote.expires_at <= self._now:
            raise Stale()
        if quote.kind != "downgrade":
            self._check_can_buy(shop, customer, new=quote.kind == "purchase")
        target = quote.request.subscription_id
        if target is not None:
            # A quote taken before the hold is not opened, paid or redeemed (re-audit of 87e52e7).
            self._check_not_held(self._subscription(shop, customer_id, target))
        return quote

    def _settle_order(self, shop: ShopState, row: PaymentRow) -> Settlement:
        payment = row.payment
        assert payment.quote_id is not None
        quote = shop.quotes[payment.quote_id][1]
        subscription = self._apply_quote(shop, row.customer_id, quote)
        row.payment = replace(payment, subscription_id=subscription.id)
        grants = quote.kind in ("purchase", "renewal")
        return Settlement(
            payment_id=payment.id,
            state="applied",
            kind=quote.kind,
            subscription_id=subscription.id,
            grant_end=subscription.expires_at if grants else None,
        )

    def _recent_invoice(
        self, shop: ShopState, customer_id: str, method: str, quote: Quote
    ) -> str | None:
        """A pending invoice younger than 15 minutes for the same order and method (spec 4.5)."""
        for row in shop.payments.values():
            payment = row.payment
            if (
                row.customer_id == customer_id
                and payment.method == method
                and payment.status == "pending"
                and payment.quote_id is not None
                and payment.created_at > self._now - REUSE_WINDOW
            ):
                old = shop.quotes[payment.quote_id][1]
                same = (old.request, old.total_kop, old.total_stars, old.tariff_id)
                if same == (quote.request, quote.total_kop, quote.total_stars, quote.tariff_id):
                    return payment.id
        return None

    def _payment(self, shop: ShopState, payment_id: str) -> PaymentRow:
        row = shop.payments.get(payment_id)
        if row is None:
            raise NotFound("Платёж не найден.")
        return row

    def _new_payment(
        self, shop: ShopState, customer_id: str, payment_id: str | None = None, **fields
    ) -> PaymentRow:
        assert shop.legal is not None
        payment = Payment(
            id=payment_id or self._id("pay"),
            payer_tg_user_id=shop.customers[customer_id].tg_user_id,
            created_at=self._now,
            terms=shop.legal.terms,
            **fields,
        )
        row = PaymentRow(payment=payment, customer_id=customer_id)
        shop.payments[payment.id] = row
        return row

    def _status(self, row: PaymentRow, status: PaymentStatus) -> None:
        check_transition(row.payment.status, status)
        row.payment = replace(row.payment, status=status)

    def _cancel(self, shop: ShopState, row: PaymentRow) -> None:
        """pending → cancelled: the reserved bonuses come back (spec 4.5)."""
        self._write_bonus(shop, on_transition(row.payment.status, "cancelled", row.spend))
        self._status(row, "cancelled")

    @staticmethod
    def _topup(row: PaymentRow) -> TopupPayment:
        return TopupPayment(
            id=row.payment.id,
            customer_id=row.customer_id,
            status=row.payment.status,
            credit_kop=row.credit_kop,
            then_pay=row.then_pay,
            balance_shortfall_kop=row.balance_shortfall_kop,
        )

    def _topups(self, shop: ShopState, customer_id: str) -> list[TopupPayment]:
        return [
            self._topup(row)
            for row in self._customer_payments(shop, customer_id)
            if row.payment.kind == "topup"
        ]

    def _accrue(self, shop: ShopState, row: PaymentRow) -> None:
        """Referral rewards of an external payment, in its transition to succeeded (spec 4.14)."""
        if not is_external(row.payment.method) or not row.accrual_kop:
            return
        referred_by = {c.id: c.referred_by_id for c in shop.customers.values()}
        settings = shop.settings.referrals
        self._write_journal(
            shop,
            accrue(
                payment_id=row.payment.id,
                amount_kop=row.accrual_kop,
                chain=referral_chain(row.customer_id, referred_by),
                levels=active_levels(settings),
                withdrawal_enabled=settings.withdrawal.enabled,
            ),
        )

    def _succeed(self, shop: ShopState, row: PaymentRow) -> Settlement:
        """A confirmed external payment or topup: one operation, as spec 4.5 and 4.13 ask."""
        prev = row.payment.status
        check_transition(prev, "succeeded")
        row.paid_at = self._now
        self._write_bonus(shop, on_transition(prev, "succeeded", row.spend))
        if row.payment.kind != "topup":
            settlement = self._settle_order(shop, row)
            self._status(row, "succeeded")
            self._accrue(shop, row)
            return settlement
        requote, available = self._requote(shop, row)
        result = settle_topup(
            self._topup(row),
            balance_kop=self._balance(shop, row.customer_id),
            bonus_balance_kop=self._bonus_balance(shop, row.customer_id),
            requote=requote,
            order_available=available,
        )
        self._write_balance(shop, result.entries)
        self._status(row, "succeeded")
        self._accrue(shop, row)
        if isinstance(result.then_pay, ThenPay):
            quote = shop.quotes[result.then_pay.quote_id][1]
            key = ("pay", result.then_pay.request_key)
            if key not in shop.once:
                shop.once[key] = self._pay_from_balance(
                    shop, row.customer_id, quote, row.payment.id
                )
        return Settlement(payment_id=row.payment.id, state="applied", kind="topup")

    def _requote(self, shop: ShopState, row: PaymentRow) -> tuple[Requote | None, bool]:
        """The order of `then_pay` priced again from its inputs (spec 4.13)."""
        if row.then_pay is None:
            return None, False
        quote = shop.quotes[row.then_pay.quote_id][1]
        try:
            again = self._price(shop, row.customer_id, quote.request, quote.id)
            self._check_can_buy(shop, shop.customers[row.customer_id], new=quote.kind == "purchase")
        except DomainError:
            return None, False
        return Requote(again.total_kop, again.bonus_kop, None, again.lines), True

    def _pay_from_balance(
        self, shop: ShopState, customer_id: str, quote: Quote, paying_topup_id: str | None
    ) -> Settlement:
        """An order paid from the main balance with its bonuses (spec 4.13 `charge_order`)."""
        if quote.kind == "downgrade" or quote.total_kop == 0:
            raise Conflict("Этот заказ не требует оплаты.", "nothing_to_pay")
        payment_id = self._id("pay")
        charge = charge_order(
            customer_id=customer_id,
            payment_id=payment_id,
            balance_kop=self._balance(shop, customer_id),
            bonus_balance_kop=self._bonus_balance(shop, customer_id),
            total_kop=quote.total_kop,
            bonus_kop=quote.bonus_kop,
            bonus_cap=shop.settings.referrals.bonus_cap,
            pending_topups=self._topups(shop, customer_id),
            paying_topup_id=paying_topup_id,
        )
        row = self._new_payment(
            shop,
            customer_id,
            payment_id,
            kind=KINDS[quote.kind],
            method="balance",
            status="succeeded",
            amount_kop=quote.total_kop,
            subscription_id=quote.request.subscription_id,
            quote_id=quote.id,
        )
        row.spend = charge.bonus
        row.paid_by_topup = paying_topup_id
        self._write_balance(shop, [charge.entry])
        self._write_bonus(shop, [charge.bonus])
        for topup_id in charge.cancel_topups:
            self._cancel(shop, shop.payments[topup_id])
        row.settlement = self._settle_order(shop, row)
        return row.settlement

    async def then_paid(self, s: ShopScope, customer_id: str, topup_id: str) -> Payment | None:
        """The order the topup's `then_pay` paid, by the topup id it was paid under (4.13)."""
        shop = self._shop(s, "then_paid")
        topup = shop.payments.get(topup_id)
        if topup is None or topup.customer_id != customer_id or topup.payment.kind != "topup":
            raise NotFound("Пополнение не найдено.")
        return next(
            (row.payment for row in shop.payments.values() if row.paid_by_topup == topup_id),
            None,
        )

    # Provider events: refunds and disputes (spec 4.5, 4.13, 4.14)

    def _recorded(self, shop: ShopState, payment_id: str) -> set[str]:
        return {ref for (pid, ref) in shop.refund_events if pid == payment_id}

    def _review(self, shop: ShopState, review: ManualReview) -> ManualReview:
        """Puts an event the rules do not process into the operations queue (plan 3.5)."""
        record_id = f"{review.payment_id}:{review.ref}"
        shop.operations[("payment_event", record_id)] = OperationRecord(
            kind="payment_event",
            id=record_id,
            state="manual_review",
            created_at=self._now,
            details=(("Платёж", review.payment_id), ("Событие", review.ref)),
            hint="Спор после выигранного спора: проверьте его у провайдера.",
            token=self._id("v"),
            can_resolve=True,
        )
        return review

    def _payment_amount(self, row: PaymentRow) -> int:
        """The amount refunds count against: a topup's credit, else the payment's own unit."""
        payment = row.payment
        if payment.kind == "topup":
            return row.credit_kop
        return payment.amount_stars if payment.method == "stars" else payment.amount_kop or 0

    def _refund(
        self, shop: ShopState, row: PaymentRow, kind: ProviderEvent, ref: str, amount: int
    ) -> ManualReview | None:
        """A refund or dispute event of a paid payment; a repeat writes nothing (spec 4.14)."""
        payment_id = row.payment.id
        recorded = self._recorded(shop, payment_id)
        if kind == "dispute":
            checked = dispute_ref(payment_id, ref, recorded)
            if isinstance(checked, ManualReview):
                return self._review(shop, checked)
        is_new = (payment_id, ref) not in shop.refund_events
        if row.payment.kind == "topup":
            before = refund_totals(shop.refund_events.values(), payment_id).reversed_net_kop
            result = topup_reversal(
                self._topup(row),
                amount,
                ref,
                kind=kind,  # type: ignore[arg-type]
                balance_kop=self._balance(shop, row.customer_id),
                reversed_before_kop=before,
                recorded_refs=recorded,
            )
            if isinstance(result, ManualReview):
                return self._review(shop, result)
            self._write_balance(shop, [result.entry])
            row.balance_shortfall_kop = result.balance_shortfall_kop
            event = result.event
        else:
            event = RefundEvent(payment_id, ref, kind, amount, 0, 0) if is_new else None
        if not is_new or event is None:
            return None  # a repeat: payment_refund_events already has it (spec 4.14)
        shop.refund_events[(payment_id, ref)] = event
        refunded = refund_totals(shop.refund_events.values(), payment_id).refunded
        whole = self._payment_amount(row)
        self._write_journal(
            shop,
            reverse(
                self._journal(shop, payment_id),
                payment_id,
                ref=ref,
                refund_amount=amount,
                refunded_total=refunded,
                payment_amount=whole,
                event_is_new=True,
            ),
        )
        status = refund_status(row.payment.status, kind, refunded=refunded, payment_amount=whole)
        if status != row.payment.status:
            self._status(row, status)
        return None

    def _won(self, shop: ShopState, row: PaymentRow, ref: str) -> None:
        """charged_back → succeeded: what the dispute took comes back (01.12.2026)."""
        payment_id = row.payment.id
        recorded = self._recorded(shop, payment_id)
        if ref + WON_SUFFIX in recorded:
            return
        dispute = shop.refund_events.get((payment_id, ref))
        if row.payment.status != "charged_back" or dispute is None or dispute.kind != "dispute":
            raise Conflict("Спора по этому платежу нет.", "no_dispute")
        if row.payment.kind == "topup":
            won = dispute_won(self._topup(row), dispute, recorded_refs=recorded)
            self._write_balance(shop, [won.entry])
            row.balance_shortfall_kop = won.balance_shortfall_kop
            event = won.event
        else:
            event = RefundEvent(
                payment_id, ref + WON_SUFFIX, "dispute_won", dispute.amount_kop, 0, 0
            )
        if event is not None:
            shop.refund_events[(payment_id, event.ref)] = event
        self._write_journal(
            shop, restore_after_dispute(self._journal(shop, payment_id), payment_id, ref)
        )
        self._status(row, "succeeded")

    def provider_event(
        self, s: ShopScope, payment_id: str, kind: ProviderEvent, ref: str, amount_kop: int
    ) -> ManualReview | None:
        """What the implementation does with a provider refund, dispute or won dispute.

        Not a port: in standalone the provider webhook calls it, in hosted the platform's
        payment worker. `MemoryHarness.provider_event` drives it in the contracts.
        """
        shop = self._shop(s)
        row = self._payment(shop, payment_id)
        if row.payment.method != "merchant":
            raise Conflict("Провайдер сообщает только об оплатах по ссылке.", "not_merchant")
        if kind == "dispute_won":
            self._won(shop, row, ref)
            return None
        if row.payment.status not in ("succeeded", "refunded", "charged_back"):
            raise Conflict("Платёж не оплачен.", "not_paid")
        return self._refund(shop, row, kind, ref, amount_kop)

    def topup_shortfall(self, s: ShopScope, payment_id: str) -> int:
        """`payments.balance_shortfall_kop` of a topup, as the owner sees it (spec 4.13)."""
        row = self._payment(self._shop(s), payment_id)
        if row.payment.kind != "topup":
            raise NotFound("Пополнение не найдено.")
        return row.balance_shortfall_kop

    def refund_to_balance(
        self, s: ShopScope, payment_id: str, amount_kop: int, refund_id: str
    ) -> None:
        """The owner's `balance-refund` of a balance payment (spec 4.13); not a port."""
        shop = self._shop(s)
        row = self._payment(shop, payment_id)
        if row.payment.method != "balance":
            raise Conflict("Возврат на баланс только у оплаты с баланса.", "not_balance")
        recorded = (
            r.entry.ref
            for r in shop.balance_rows
            if r.entry.payment_id == payment_id and r.entry.kind == "refund" and r.entry.ref
        )
        charged = next(
            r.entry.customer_id
            for r in shop.balance_rows
            if r.entry.payment_id == payment_id and r.entry.kind == "charge"
        )
        refund = balance_refund(
            BalancePayment(
                id=payment_id,
                customer_id=charged,
                amount_kop=row.payment.amount_kop or 0,
                status=row.payment.status,
                refunded_kop=row.refunded_kop,
            ),
            amount_kop,
            refund_id,
            recorded_refs=recorded,
        )
        self._write_balance(shop, [refund.entry])
        row.refunded_kop = refund.refunded_kop
        if refund.status != row.payment.status:
            self._status(row, refund.status)

    def adjust_balance(
        self, s: ShopScope, customer_id: str, delta_kop: int, comment: str, ref: str
    ) -> None:
        """The owner's manual change of the balance with a comment (spec 4.13); not a port."""
        shop = self._shop(s)
        self._customer(shop, customer_id)
        entry = owner_adjustment(
            customer_id=customer_id,
            balance_kop=self._balance(shop, customer_id),
            delta_kop=delta_kop,
            comment=comment,
            actor_id="owner",
            ref=ref,
        )
        self._write_balance(shop, [entry])

    def reassign_subscription(self, s: ShopScope, subscription_id: str, customer_id: str) -> None:
        """The owner's reassignment (spec 4.4): payments follow, payer and charges stay."""
        shop = self._shop(s)
        self._customer(shop, customer_id)
        _, subscription = shop.subscriptions[subscription_id]
        seq = 1 + sum(owner == customer_id for owner, _ in shop.subscriptions.values())
        shop.subscriptions[subscription_id] = (customer_id, replace(subscription, seq=seq))
        for row in shop.payments.values():
            if row.payment.subscription_id == subscription_id:
                row.customer_id = customer_id
        self._request_sync(shop, subscription_id)

    def set_payer(self, s: ShopScope, payment_id: str, tg_user_id: int) -> None:
        """Records another Telegram account as the payer of a payment (spec 3.3, 4.4)."""
        row = self._payment(self._shop(s), payment_id)
        row.payment = replace(row.payment, payer_tg_user_id=tg_user_id)

    def cancel_payment(self, s: ShopScope, payment_id: str) -> None:
        """The system cancels a pending payment: expired link or provider webhook (spec 4.5)."""
        shop = self._shop(s)
        self._cancel(shop, self._payment(shop, payment_id))

    # Payments

    async def open(self, s: ShopScope, customer_id: str, request: PaymentRequest) -> Payment:
        """An invoice for the customer's own quote; one per request_key (spec 4.5)."""
        shop = self._shop(s, "open")

        def make() -> str:
            quote = self._order(shop, customer_id, request.quote_id)
            if quote.kind == "downgrade" or quote.total_kop == 0:
                raise Conflict("Этот заказ не требует оплаты.", "nothing_to_pay")
            if shop.settings.balance.enabled:
                raise Conflict("Заказ оплачивается с баланса.", "balance_only")
            stars = request.method == "stars"
            if stars and (quote.total_stars is None or not self._sales(shop).stars_ok):
                raise InvalidInput("Звёздами этот заказ не оплатить.")
            if stars and quote.total_stars is not None:
                check_invoice_stars(quote.total_stars)
            reused = self._recent_invoice(shop, customer_id, request.method, quote)
            if reused is not None:
                return reused
            payment_id = self._id("pay")
            spend = reserve(
                customer_id, payment_id, self._bonus_balance(shop, customer_id), quote.bonus_kop
            )
            row = self._new_payment(
                shop,
                customer_id,
                payment_id,
                kind=KINDS[quote.kind],
                method=request.method,
                status="pending",
                amount_kop=None if stars else quote.total_kop,
                amount_stars=quote.total_stars if stars else None,
                subscription_id=quote.request.subscription_id,
                quote_id=quote.id,
                expires_at=self._now + STARS_TTL if stars else None,
            )
            row.spend, row.accrual_kop = spend, quote.total_kop
            self._write_bonus(shop, [spend])
            return payment_id

        return shop.payments[self._once(shop, "open", request.request_key, make)].payment

    async def redeem(
        self, s: ShopScope, customer_id: str, quote_id: str, request_key: str
    ) -> Settlement:
        """A downgrade, or an order bonuses cover or that costs 0, without an invoice (4.4, 4.5)."""
        shop = self._shop(s, "redeem")

        def make() -> Settlement:
            quote = self._order(shop, customer_id, quote_id)
            if quote.kind == "downgrade":
                subscription = self._apply_quote(shop, customer_id, quote)
                return Settlement(
                    payment_id=None,
                    state="applied",
                    kind="downgrade",
                    subscription_id=subscription.id,
                )
            if quote.total_kop != 0:
                raise Conflict("Заказ нужно оплатить.", "payment_required")
            payment_id = self._id("pay")
            spend = reserve(
                customer_id, payment_id, self._bonus_balance(shop, customer_id), quote.bonus_kop
            )
            row = self._new_payment(
                shop,
                customer_id,
                payment_id,
                kind=KINDS[quote.kind],
                method="bonus",
                status="succeeded",
                amount_kop=0,
                quote_id=quote.id,
            )
            row.spend = spend
            self._write_bonus(shop, [spend])
            row.settlement = self._settle_order(shop, row)
            return row.settlement

        return self._once(shop, "redeem", request_key, make)

    async def for_payer(self, s: ShopScope, payment_id: str, payer_tg_id: int) -> Payment | None:
        """The payment of this payer, without network calls (spec 4.5)."""
        shop = self._shop(s, "for_payer")
        row = shop.payments.get(payment_id)
        if row is None or row.payment.payer_tg_user_id != payer_tg_id:
            return None
        return row.payment

    async def settle(self, s: ShopScope, payment_id: str, fact: PaymentFact) -> Settlement:
        """Records a confirmed payment once; a repeat returns the result with `repeated`."""
        shop = self._shop(s, "settle")
        row = self._payment(shop, payment_id)
        if row.settlement is not None:
            return replace(row.settlement, repeated=True)
        if row.payment.method != fact.source:
            raise Conflict("Способ оплаты не совпадает.", "method_mismatch")
        row.tg_charge_id = fact.tg_charge_id
        row.settlement = self._succeed(shop, row)
        return row.settlement

    async def mark_refunded(self, s: ShopScope, payment_id: str, tg_charge_id: str) -> Payment:
        """A stars refund: refunded once, referral accruals reversed (spec 4.5, 4.14)."""
        shop = self._shop(s, "mark_refunded")
        row = self._payment(shop, payment_id)
        if row.tg_charge_id is None or row.tg_charge_id != tg_charge_id:
            raise NotFound("Платёж не найден.")
        if row.payment.status == "succeeded":
            self._refund(shop, row, "refund", tg_charge_id, self._payment_amount(row))
        return row.payment

    async def claim_stars_invoice(self, s: ShopScope, payment_id: str) -> bool:
        """True for the first claim, and for one older than `INVOICE_CLAIM_TTL` unless the
        invoice was marked sent (spec 4.5)."""
        row = self._payment(self._shop(s, "claim_stars_invoice"), payment_id)
        claimed = row.invoice_claimed_at
        if row.invoice_sent or (claimed is not None and self._now - claimed < INVOICE_CLAIM_TTL):
            return False
        row.invoice_claimed_at = self._now
        return True

    async def release_stars_invoice(self, s: ShopScope, payment_id: str) -> None:
        """The invoice did not go out: the next claim sends it (spec 4.5)."""
        row = self._payment(self._shop(s, "release_stars_invoice"), payment_id)
        row.invoice_claimed_at = None

    async def stars_invoice_sent(self, s: ShopScope, payment_id: str) -> None:
        """The invoice went out: the claim is final (spec 4.5)."""
        self._payment(self._shop(s, "stars_invoice_sent"), payment_id).invoice_sent = True

    # MerchantGateway

    async def methods(self, s: ShopScope) -> list[MerchantMethod]:
        """Enabled merchant methods of the shop (plan 5.2)."""
        shop = self._shop(s, "methods")
        return [
            MerchantMethod(
                id=method, title=MERCHANT_METHODS.get(method, method), min_kop=MERCHANT_MIN_KOP
            )
            for method, enabled in shop.settings.payments.methods.items()
            if enabled
        ]

    async def request_invoice(
        self, s: ShopScope, payment_id: str, notice: MessageRef
    ) -> InvoiceState:
        """The fake provider makes the link at once; a repeat gives the same link (spec 4.5)."""
        shop = self._shop(s, "request_invoice")
        row = self._payment(shop, payment_id)
        if row.payment.method != "merchant":
            raise Conflict("Счёт не по ссылке.", "not_merchant")
        if payment_id not in shop.invoices:
            if row.payment.status != "pending":
                return InvoiceState(status="failed", reason=row.payment.status)
            shop.invoices[payment_id] = InvoiceState(
                status="ready", url=f"{PAY_URL}/{payment_id}", expires_at=self._now + INVOICE_TTL
            )
        return shop.invoices[payment_id]

    async def request_check(self, s: ShopScope, payment_id: str) -> PaymentCheck:
        """Asks the fake provider and records the payment if it is paid (spec 4.5)."""
        shop = self._shop(s, "request_check")
        row = self._payment(shop, payment_id)
        if row.settlement is not None:
            return PaymentCheck(status="paid", settlement=replace(row.settlement, repeated=True))
        if payment_id in shop.provider_paid:
            fact = PaymentFact(
                source="merchant", paid_at=self._now, amount_kop=row.payment.amount_kop
            )
            return PaymentCheck(status="paid", settlement=await self.settle(s, payment_id, fact))
        if row.payment.status in ("cancelled", "failed"):
            return PaymentCheck(status=row.payment.status)
        return PaymentCheck(status="unpaid")

    # Balance

    async def account(self, s: ShopScope, customer_id: str) -> BalanceAccount:
        """Main and bonus balances (spec 4.13)."""
        shop = self._shop(s, "account")
        self._customer(shop, customer_id)
        return BalanceAccount(
            balance_kop=self._balance(shop, customer_id),
            bonus_balance_kop=self._bonus_balance(shop, customer_id),
        )

    async def history(
        self, s: ShopScope, customer_id: str, cursor: str | None = None, limit: int = 10
    ) -> LedgerPage:
        """Balance and bonus entries, newest first (`money.balance.history_page`, spec 4.13)."""
        shop = self._shop(s, "history")
        self._customer(shop, customer_id)
        return history_page(self._ledger_entries(shop, customer_id), cursor, limit)

    async def topup(self, s: ShopScope, customer_id: str, request: TopupRequest) -> Payment:
        """A pending topup priced by `plan_topup`; a new «top up and pay» replaces the old one."""
        shop = self._shop(s, "topup")

        def make() -> str:
            self._customer(shop, customer_id)
            payments = shop.settings.payments
            plan = plan_topup(
                request,
                balance_enabled=shop.settings.balance.enabled,
                min_payment_kop=MERCHANT_MIN_KOP,
                merchant_min_kop=MERCHANT_MIN_KOP,
                stars_rate=payments.stars_rate if payments.stars_enabled else None,
            )
            snapshot = None
            if request.then_pay_quote_id is not None:
                quote = self._order(shop, customer_id, request.then_pay_quote_id)
                snapshot = ThenPaySnapshot(
                    quote.id, quote.total_kop, quote.bonus_kop, None, quote.lines
                )
                for topup_id in superseded_then_pay(self._topups(shop, customer_id)):
                    self._cancel(shop, shop.payments[topup_id])
            stars = plan.method == "stars"
            row = self._new_payment(
                shop,
                customer_id,
                kind="topup",
                method=plan.method,
                status="pending",
                amount_kop=plan.amount_kop,
                amount_stars=plan.amount_stars,
                expires_at=self._now + STARS_TTL if stars else None,
                then_pay_quote_id=request.then_pay_quote_id,
            )
            row.credit_kop = row.accrual_kop = plan.credit_kop
            row.then_pay = snapshot
            return row.payment.id

        return shop.payments[self._once(shop, "topup", request.request_key, make)].payment

    async def pay(
        self, s: ShopScope, customer_id: str, quote_id: str, request_key: str
    ) -> Settlement:
        """Pays the order from the main balance in one step (spec 4.13)."""
        shop = self._shop(s, "pay")

        def make() -> Settlement:
            quote = self._order(shop, customer_id, quote_id)
            return self._pay_from_balance(shop, customer_id, quote, None)

        return self._once(shop, "pay", request_key, make)
