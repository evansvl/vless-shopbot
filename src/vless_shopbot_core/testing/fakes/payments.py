"""Fake payments, merchant gateway and main balance.

Only the rules the 1.4 contracts check are here. The money rules of spec 4.13 and 4.14
(referral accruals, reversals, bonuses, «top up and pay») come with row 1.7: see
`contracts.TODO_1_7`.
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import timedelta

from ...errors import Conflict, InsufficientFunds, InvalidInput, NotFound, Stale
from ...models import (
    BalanceAccount,
    InvoiceState,
    LedgerEntry,
    LedgerPage,
    MerchantMethod,
    MessageRef,
    Payment,
    PaymentCheck,
    PaymentFact,
    PaymentKind,
    PaymentRequest,
    Quote,
    Settlement,
    ShopScope,
    TopupRequest,
)
from ..data import MERCHANT_METHODS, MERCHANT_MIN_KOP, PAY_URL
from .state import PaymentRow, ShopState
from .subscriptions import SubscriptionPorts

STARS_TTL = timedelta(minutes=60)
INVOICE_TTL = timedelta(hours=1)
REUSE_WINDOW = timedelta(minutes=15)
KINDS: dict[str, PaymentKind] = {
    "purchase": "purchase",
    "renewal": "renewal",
    "upgrade": "upgrade",
    "devices": "devices",
}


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
        return quote

    def _settle_order(self, shop: ShopState, row: PaymentRow) -> Settlement:
        payment = row.payment
        if payment.kind == "topup":
            self._ledger(shop, row.customer_id, "topup", payment.amount_kop or 0, payment.id)
            return Settlement(payment_id=payment.id, state="applied", kind="topup")
        assert payment.quote_id is not None
        quote = shop.quotes[payment.quote_id][1]
        subscription = self._apply_quote(shop, row.customer_id, quote)
        row.payment = replace(payment, subscription_id=subscription.id)
        return self._settlement(payment.id, quote, subscription.id, subscription.expires_at)

    @staticmethod
    def _settlement(payment_id, quote: Quote, subscription_id: str, expires_at) -> Settlement:
        grants = quote.kind in ("purchase", "renewal")
        return Settlement(
            payment_id=payment_id,
            state="applied",
            kind=quote.kind,
            subscription_id=subscription_id,
            grant_end=expires_at if grants else None,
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

    def _new_payment(self, shop: ShopState, customer_id: str, **fields) -> Payment:
        assert shop.legal is not None
        payment = Payment(
            id=self._id("pay"),
            payer_tg_user_id=shop.customers[customer_id].tg_user_id,
            created_at=self._now,
            terms=shop.legal.terms,
            **fields,
        )
        shop.payments[payment.id] = PaymentRow(payment=payment, customer_id=customer_id)
        return payment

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
            reused = self._recent_invoice(shop, customer_id, request.method, quote)
            if reused is not None:
                return reused
            payment = self._new_payment(
                shop,
                customer_id,
                kind=KINDS[quote.kind],
                method=request.method,
                status="pending",
                amount_kop=None if stars else quote.total_kop,
                amount_stars=quote.total_stars if stars else None,
                subscription_id=quote.request.subscription_id,
                quote_id=quote.id,
                expires_at=self._now + STARS_TTL if stars else None,
            )
            return payment.id

        return shop.payments[self._once(shop, "open", request.request_key, make)].payment

    async def redeem(
        self, s: ShopScope, customer_id: str, quote_id: str, request_key: str
    ) -> Settlement:
        """A downgrade or a zero total without an external invoice (spec 4.4, 4.5)."""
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
            payment = self._new_payment(
                shop,
                customer_id,
                kind=KINDS[quote.kind],
                method="bonus",
                status="succeeded",
                amount_kop=0,
                quote_id=quote.id,
            )
            row = shop.payments[payment.id]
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
        row.settlement = self._settle_order(shop, row)
        row.tg_charge_id = fact.tg_charge_id
        row.payment = replace(row.payment, status="succeeded")
        return row.settlement

    async def mark_refunded(self, s: ShopScope, payment_id: str, tg_charge_id: str) -> Payment:
        """Marks a stars payment refunded once (spec 4.5); reversals come in 1.7."""
        shop = self._shop(s, "mark_refunded")
        row = self._payment(shop, payment_id)
        if row.tg_charge_id is None or row.tg_charge_id != tg_charge_id:
            raise NotFound("Платёж не найден.")
        if row.payment.status == "succeeded":
            row.payment = replace(row.payment, status="refunded")
        return row.payment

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

    def _ledger(
        self, shop: ShopState, customer_id: str, kind: str, amount: int, payment_id: str | None
    ) -> None:
        entry = LedgerEntry(
            id=self._id("entry"),
            account="balance",
            kind=kind,
            amount_kop=amount,
            created_at=self._now,
            payment_id=payment_id,
        )
        shop.balance_ledger.setdefault(customer_id, []).append(entry)

    @staticmethod
    def _balance(shop: ShopState, customer_id: str) -> int:
        return sum(e.amount_kop for e in shop.balance_ledger.get(customer_id, []))

    async def account(self, s: ShopScope, customer_id: str) -> BalanceAccount:
        """Main and bonus balances (spec 4.13)."""
        shop = self._shop(s, "account")
        self._customer(shop, customer_id)
        bonus = sum(e.amount_kop for e in shop.bonus_ledger.get(customer_id, []))
        return BalanceAccount(balance_kop=self._balance(shop, customer_id), bonus_balance_kop=bonus)

    async def history(
        self, s: ShopScope, customer_id: str, cursor: str | None = None, limit: int = 10
    ) -> LedgerPage:
        """Balance and bonus entries, newest first; the cursor is an offset (spec 4.13)."""
        shop = self._shop(s, "history")
        self._customer(shop, customer_id)
        entries = shop.balance_ledger.get(customer_id, []) + shop.bonus_ledger.get(customer_id, [])
        ordered = sorted(entries, key=lambda e: int(e.id.rsplit("-", 1)[1]), reverse=True)
        start = int(cursor) if cursor else 0
        page = ordered[start : start + max(1, limit)]
        end = start + len(page)
        return LedgerPage(entries=tuple(page), next_cursor=str(end) if end < len(ordered) else None)

    async def topup(self, s: ShopScope, customer_id: str, request: TopupRequest) -> Payment:
        """A pending topup payment; `then_pay` is only stored, 1.7 runs it (spec 4.13)."""
        shop = self._shop(s, "topup")

        def make() -> str:
            self._customer(shop, customer_id)
            if not shop.settings.balance.enabled:
                raise Conflict("Пополнение баланса выключено.", "balance_disabled")
            stars = None
            if request.method == "stars":
                rate = shop.settings.payments.stars_rate
                if not shop.settings.payments.stars_enabled or rate is None:
                    raise InvalidInput("Пополнение звёздами недоступно.")
                stars = max(1, math.ceil(request.amount_kop / (rate * 100)))
            elif request.amount_kop < MERCHANT_MIN_KOP:
                raise InvalidInput("Сумма меньше минимальной.")
            payment = self._new_payment(
                shop,
                customer_id,
                kind="topup",
                method=request.method,
                status="pending",
                amount_kop=request.amount_kop,
                amount_stars=stars,
                expires_at=self._now + STARS_TTL if stars else None,
                then_pay_quote_id=request.then_pay_quote_id,
            )
            return payment.id

        return shop.payments[self._once(shop, "topup", request.request_key, make)].payment

    async def pay(
        self, s: ShopScope, customer_id: str, quote_id: str, request_key: str
    ) -> Settlement:
        """Pays the order from the main balance in one step (spec 4.13)."""
        shop = self._shop(s, "pay")

        def make() -> Settlement:
            quote = self._order(shop, customer_id, quote_id)
            if quote.kind == "downgrade":
                raise Conflict("Этот заказ не требует оплаты.", "nothing_to_pay")
            balance = self._balance(shop, customer_id)
            if balance < quote.total_kop:
                raise InsufficientFunds(quote.total_kop - balance)
            payment = self._new_payment(
                shop,
                customer_id,
                kind=KINDS[quote.kind],
                method="balance",
                status="succeeded",
                amount_kop=quote.total_kop,
                subscription_id=quote.request.subscription_id,
                quote_id=quote.id,
            )
            self._ledger(shop, customer_id, "charge", -quote.total_kop, payment.id)
            row = shop.payments[payment.id]
            row.settlement = self._settle_order(shop, row)
            return row.settlement

        return self._once(shop, "pay", request_key, make)
