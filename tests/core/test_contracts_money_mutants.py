"""Each money contract fails on a fake that breaks exactly its rule, at the rule's assertion.

`BROKEN` pairs a deliberately broken `MemoryPlatform` with the contract it must fail and a piece
of the contract line where it must fail (`failure_line`), so a contract cannot pass a broken
fake by luck or fail it for an unrelated reason.
"""

import copy
from dataclasses import replace
from unittest.mock import patch

import pytest

from vless_shopbot_core.consent import NO_DOCUMENTS
from vless_shopbot_core.errors import Conflict, DomainError, InvalidInput, Stale, TemporaryFailure
from vless_shopbot_core.models import LedgerPage
from vless_shopbot_core.money import balance as money_balance
from vless_shopbot_core.money.balance import Requote
from vless_shopbot_core.money.bonuses import release
from vless_shopbot_core.money.referrals import JournalEntry, annul
from vless_shopbot_core.money.stars import MAX_INVOICE_STARS
from vless_shopbot_core.testing.contracts import CONTRACTS, failure_line, money, money_rules
from vless_shopbot_core.testing.fakes import MemoryHarness, MemoryPlatform
from vless_shopbot_core.testing.fakes import payments as fake_payments
from vless_shopbot_core.testing.fakes.state import PaymentRow, Sent

CONTRACT = {item.id: item for item in CONTRACTS}


def _without(name, kinds):
    """A platform whose journals silently drop entries of these kinds."""

    class Dropping(MemoryPlatform):
        def _write_journal(self, shop, entries):
            kept = [e for e in entries if e is not None and e.kind not in kinds]
            return super()._write_journal(shop, kept)

        def _write_bonus(self, shop, entries):
            kept = [e for e in entries if e is not None and e.kind not in kinds]
            return super()._write_bonus(shop, kept)

        def _write_balance(self, shop, entries):
            kept = [e for e in entries if e is not None and e.kind not in kinds]
            return super()._write_balance(shop, kept)

    Dropping.__name__ = Dropping.__qualname__ = name
    return Dropping


class _Setting:
    """Runs a fake method with one stored setting overridden, then puts the settings back."""

    def __init__(self, shop, path, value):
        self.shop, self.path, self.value = shop, path, value

    def __enter__(self):
        self.saved = copy.deepcopy(self.shop.stored)
        node = self.shop.stored
        *parents, last = self.path.split(".")
        for part in parents:
            node = node.setdefault(part, {})
        node[last] = self.value

    def __exit__(self, *exc):
        self.shop.stored = self.saved


NoReversal = _without("NoReversal", {"reversal", "referral_reversal"})
NoRestore = _without("NoRestore", {"restore", "referral_restore"})
RejectKeepsHold = _without("RejectKeepsHold", {"release"})
NoLateSpend = _without("NoLateSpend", {"spend_late"})
NoBonusReserve = _without("NoBonusReserve", {"spend"})
NoBalanceRestore = _without("NoBalanceRestore", {"dispute_won"})
NoHold = _without("NoHold", {"hold", "release"})


# Accruals


class OneLevel(MemoryPlatform):
    def _write_journal(self, shop, entries):
        kept = [e for e in entries if e is not None and (e.level or 1) == 1]
        return super()._write_journal(shop, kept)


class WrongJournal(MemoryPlatform):
    def _write_journal(self, shop, entries):
        moved = [
            JournalEntry("referral", "reward", e.customer_id, e.amount_kop, e.level, e.payment_id)
            if e is not None and e.kind == "referral"
            else e
            for e in entries
        ]
        return super()._write_journal(shop, moved)


class BalancePaymentAccrues(MemoryPlatform):
    def _pay_from_balance(self, shop, customer_id, quote, paying_topup_id):
        settled = super()._pay_from_balance(shop, customer_id, quote, paying_topup_id)
        row = shop.payments[settled.payment_id]
        external = PaymentRow(
            replace(row.payment, method="merchant"),
            row.customer_id,
            accrual_kop=row.payment.amount_kop,
        )
        self._accrue(shop, external)
        return settled


class StarsAccrueInStars(MemoryPlatform):
    def _accrue(self, shop, row):
        if row.payment.method == "stars" and row.payment.amount_stars:
            row.accrual_kop = row.payment.amount_stars
        super()._accrue(shop, row)


# Refunds and disputes


class FullReversal(MemoryPlatform):
    def _payment_amount(self, row):
        return 1


class RepeatReverses(MemoryPlatform):
    def _refund(self, shop, row, kind, ref, amount):
        if (row.payment.id, ref) in shop.refund_events:
            ref = f"{ref}-again"
        return super()._refund(shop, row, kind, ref, amount)


class ForgetsEmptyEvents(MemoryPlatform):
    def _refund(self, shop, row, kind, ref, amount):
        result = super()._refund(shop, row, kind, ref, amount)
        event = shop.refund_events.get((row.payment.id, ref))
        if event is not None and event.reversed_kop == 0:
            del shop.refund_events[(row.payment.id, ref)]
        return result


class RefundReturnsBonuses(MemoryPlatform):
    def _refund(self, shop, row, kind, ref, amount):
        result = super()._refund(shop, row, kind, ref, amount)
        if row.spend is not None:
            self._write_bonus(shop, [release(row.spend)])
        return result


class ReversalToCurrentJournal(MemoryPlatform):
    def _write_journal(self, shop, entries):
        current = "referral" if shop.settings.referrals.withdrawal.enabled else "bonus"
        kind = {"referral": "reversal", "bonus": "referral_reversal"}[current]
        moved = [
            replace(e, journal=current, kind=kind)
            if e is not None and e.kind in ("reversal", "referral_reversal")
            else e
            for e in entries
        ]
        return super()._write_journal(shop, moved)


class NoManualReview(MemoryPlatform):
    def _review(self, shop, review):
        return review


class RefundIgnoresAnnulment(MemoryPlatform):
    @staticmethod
    def _journal(shop, payment_id=None):
        entries = MemoryPlatform._journal(shop, payment_id)
        if payment_id is None:
            return entries
        return [e for e in entries if not (e.ref or "").startswith("annulment")]


class AnnulOncePerAccrual(MemoryPlatform):
    def owner_annuls(self, s, payment_id, customer_id, level, comment):
        shop = self._shop(s)
        entries = self._journal(shop, payment_id)
        accrual = next(e for e in entries if e.customer_id == customer_id and e.level == level)
        entry = annul(accrual, entries, comment=comment, actor="owner")
        self._write_journal(shop, [entry and replace(entry, ref="annulment")])


class NoShortfall(MemoryPlatform):
    def topup_shortfall(self, s, payment_id):
        return 0


class RefundsAnyAmount(MemoryPlatform):
    def refund_to_balance(self, s, payment_id, amount_kop, refund_id):
        row = self._payment(self._shop(s), payment_id)
        whole = row.payment
        row.payment = replace(whole, amount_kop=(whole.amount_kop or 0) * 10)
        try:
            super().refund_to_balance(s, payment_id, amount_kop, refund_id)
        finally:
            row.payment = replace(row.payment, amount_kop=whole.amount_kop)


class AdjustWithoutComment(MemoryPlatform):
    def adjust_balance(self, s, customer_id, delta_kop, comment, ref):
        super().adjust_balance(s, customer_id, delta_kop, comment.strip() or "auto", ref)


class LeaksAcrossShops(MemoryPlatform):
    def _payment(self, shop, payment_id):
        for other in self._shops.values():
            if payment_id in other.payments:
                return other.payments[payment_id]
        return super()._payment(shop, payment_id)


# Bonuses, «top up and pay», topups


class ThenPayAlways(MemoryPlatform):
    def _requote(self, shop, row):
        if row.then_pay is None:
            return None, False
        snap = row.then_pay
        return Requote(snap.total_kop, snap.bonus_kop, snap.promo_code_id, snap.lines), True


class NoThenPay(MemoryPlatform):
    def _succeed(self, shop, row):
        row.then_pay = None
        return super()._succeed(shop, row)


class TopupsNeverCancelled(MemoryPlatform):
    def _cancel(self, shop, row):
        if row.payment.kind != "topup":
            super()._cancel(shop, row)


class BonusUncapped(MemoryPlatform):
    def _price(self, shop, customer_id, request, quote_id):
        with _Setting(shop, "referrals.bonus_cap", 100):
            return super()._price(shop, customer_id, request, quote_id)


class InvoiceWithBalanceOn(MemoryPlatform):
    async def open(self, s, customer_id, request):
        with _Setting(self._shop(s), "balance.enabled", False):
            return await super().open(s, customer_id, request)


class TopupAlways(MemoryPlatform):
    async def topup(self, s, customer_id, request):
        with _Setting(self._shop(s), "balance.enabled", True):
            return await super().topup(s, customer_id, request)


class HistoryWithoutBonus(MemoryPlatform):
    def _ledger_entries(self, shop, customer_id):
        entries = super()._ledger_entries(shop, customer_id)
        return [e for e in entries if e.account == "balance"]


class OldestFirst(MemoryPlatform):
    async def history(self, s, customer_id, cursor=None, limit=10):
        entries = self._ledger_entries(self._shop(s), customer_id)
        ordered = sorted(entries, key=lambda e: (e.created_at, len(e.id), e.id))
        start = int(cursor or 0)
        more = start + limit < len(ordered)
        return LedgerPage(
            tuple(ordered[start : start + limit]), str(start + limit) if more else None
        )


class NoTopupMinimum(MemoryPlatform):
    async def topup(self, s, customer_id, request):
        if request.method == "merchant" and request.amount_kop < 10_000:
            request = replace(request, amount_kop=10_000)
        return await super().topup(s, customer_id, request)


class TopupDiscounted(MemoryPlatform):
    async def topup(self, s, customer_id, request):
        amount = request.amount_kop * 95 // 100
        return await super().topup(s, customer_id, replace(request, amount_kop=amount))


class TopupTwice(MemoryPlatform):
    async def topup(self, s, customer_id, request):
        fresh = replace(request, request_key=self._id("ignored"))
        return await super().topup(s, customer_id, fresh)


class CreditsTwice(MemoryPlatform):
    def _write_balance(self, shop, entries):
        doubled = [
            replace(e, amount_kop=e.amount_kop * 2) if e is not None and e.kind == "topup" else e
            for e in entries
        ]
        return super()._write_balance(shop, doubled)


class ChargesTwice(MemoryPlatform):
    async def pay(self, s, customer_id, quote_id, request_key):
        return await super().pay(s, customer_id, quote_id, self._id("ignored"))


class ChargesBeforeFailing(MemoryPlatform):
    async def pay(self, s, customer_id, quote_id, request_key):
        shop = self._shop(s)
        if "pay" in shop.failures:
            shop.failures.discard("pay")
            await super().pay(s, customer_id, quote_id, request_key)
            raise TemporaryFailure("failed after writing")
        return await super().pay(s, customer_id, quote_id, request_key)


class BalanceWithoutTerms(MemoryPlatform):
    def _pay_from_balance(self, shop, customer_id, quote, paying_topup_id):
        settled = super()._pay_from_balance(shop, customer_id, quote, paying_topup_id)
        row = shop.payments[settled.payment_id]
        row.payment = replace(row.payment, terms=NO_DOCUMENTS)
        return settled


class GuessesThenPaid(MemoryPlatform):
    """Takes the newest balance payment after a paid topup, as a ledger guess would."""

    async def then_paid(self, s, customer_id, topup_id):
        await super().then_paid(s, customer_id, topup_id)
        shop = self._shop(s)
        if shop.payments[topup_id].payment.status != "succeeded":
            return None
        paid = [
            row.payment
            for row in shop.payments.values()
            if row.customer_id == customer_id and row.payment.method == "balance"
        ]
        return paid[-1] if paid else None


class RedeemWithoutTerms(MemoryPlatform):
    async def redeem(self, s, customer_id, quote_id, request_key):
        settled = await super().redeem(s, customer_id, quote_id, request_key)
        row = self._shop(s, "redeem").payments.get(settled.payment_id or "")
        if row is not None:
            row.payment = replace(row.payment, terms=NO_DOCUMENTS)
        return settled


class Overdraws(MemoryPlatform):
    @staticmethod
    def _balance(shop, customer_id):
        return 10**9


class StartsWithBonus(MemoryPlatform):
    def _bonus_balance(self, shop, customer_id):
        return super()._bonus_balance(shop, customer_id) + 1


class WelcomeForever(MemoryPlatform):
    @staticmethod
    def _paid_kinds(shop, customer_id):
        return []


# Referral screen and withdrawal


class NoInvitedCount(MemoryPlatform):
    async def info(self, s, customer_id):
        found = await super().info(s, customer_id)
        levels = tuple(replace(level, invited=0) for level in found.levels)
        return replace(found, levels=levels)


class FullDetailsHint(MemoryPlatform):
    async def save_payout_details(self, s, customer_id, method, details):
        saved = await super().save_payout_details(s, customer_id, method, details)
        shop = self._shop(s)
        stored = shop.payout[(customer_id, method)]
        shop.payout[(customer_id, method)] = (stored[0], details, stored[2])
        return replace(saved, hint=details)


class AnyMethod(MemoryPlatform):
    async def save_payout_details(self, s, customer_id, method, details):
        with _Setting(self._shop(s), "referrals.withdrawal.methods", ["card", "sbp"]):
            return await super().save_payout_details(s, customer_id, method, details)


class PayoutIgnoresSwitch(MemoryPlatform):
    async def info(self, s, customer_id):
        return replace(await super().info(s, customer_id), payout="withdrawal")


class WithdrawsOnCredit(MemoryPlatform):
    def _referral_balance(self, shop, customer_id):
        return 10**9


class CancelsAnyRequest(MemoryPlatform):
    async def cancel_withdrawal(self, s, customer_id, withdrawal_id, request_key):
        shop = self._shop(s)
        if withdrawal_id in shop.withdrawals:
            return self._decide(shop, withdrawal_id, "cancel", None)
        return await super().cancel_withdrawal(s, customer_id, withdrawal_id, request_key)


class NoPendingCheck(MemoryPlatform):
    async def request_withdrawal(
        self, s, customer_id, method, amount_kop, details_seen, request_key
    ):
        shop = self._shop(s)
        pending = {k: v for k, v in shop.withdrawals.items() if v[1].status == "pending"}
        for k, (owner, request) in pending.items():
            shop.withdrawals[k] = (owner, replace(request, status="paid"))
        try:
            return await super().request_withdrawal(
                s, customer_id, method, amount_kop, details_seen, request_key
            )
        finally:
            shop.withdrawals.update(pending)


class NoMinimum(MemoryPlatform):
    async def request_withdrawal(
        self, s, customer_id, method, amount_kop, details_seen, request_key
    ):
        if (customer_id, method) in self._shop(s).payout:
            amount_kop = max(amount_kop, 10_000)
        return await super().request_withdrawal(
            s, customer_id, method, amount_kop, details_seen, request_key
        )


class NoDecisionGuard(MemoryPlatform):
    def _decide(self, shop, withdrawal_id, action, reason):
        customer_id, request = shop.withdrawals[withdrawal_id]
        shop.withdrawals[withdrawal_id] = (customer_id, replace(request, status="pending"))
        return super()._decide(shop, withdrawal_id, action, reason)


class NoFlags(MemoryPlatform):
    def _flags(self, shop, customer_id):
        return ()


class DisabledMethodWithoutCode(MemoryPlatform):
    async def save_payout_details(self, s, customer_id, method, details):
        try:
            return await super().save_payout_details(s, customer_id, method, details)
        except InvalidInput as error:
            raise InvalidInput(error.message) from error


class SilentRequest(MemoryPlatform):
    def _tell_owner(self, shop, kind, request):
        if kind != "withdrawal_requested":
            super()._tell_owner(shop, kind, request)


class OwnerToldOnRefusal(MemoryPlatform):
    async def request_withdrawal(
        self, s, customer_id, method, amount_kop, details_seen, request_key
    ):
        try:
            return await super().request_withdrawal(
                s, customer_id, method, amount_kop, details_seen, request_key
            )
        except DomainError:
            shop = self._shop(s)
            shop.sent.append(Sent("owner", "refused:" + request_key, "withdrawal_requested"))
            raise


class OwnerToldOnEveryCall(MemoryPlatform):
    async def request_withdrawal(
        self, s, customer_id, method, amount_kop, details_seen, request_key
    ):
        made = await super().request_withdrawal(
            s, customer_id, method, amount_kop, details_seen, request_key
        )
        shop = self._shop(s)
        shop.sent.append(Sent("owner", f"again:{len(shop.sent)}", "withdrawal_requested"))
        return made


class SilentDecision(MemoryPlatform):
    def _tell_customer(self, s, customer_id, request):
        self._shop(s, "to_customer")


class DecisionToldOnCancel(MemoryPlatform):
    async def cancel_withdrawal(self, s, customer_id, withdrawal_id, request_key):
        cancelled = await super().cancel_withdrawal(s, customer_id, withdrawal_id, request_key)
        self._shop(s).sent.append(Sent(customer_id, "cancel:" + request_key, "Заявка отменена."))
        return cancelled


class NoticeOnlyOnFirstDecision(MemoryPlatform):
    def owner_decides_withdrawal(self, s, withdrawal_id, action, reason):
        before = self._shop(s).withdrawals.get(withdrawal_id)
        if before is not None and before[1].status != "pending":
            return self._decide(self._shop(s), withdrawal_id, action, reason)
        return super().owner_decides_withdrawal(s, withdrawal_id, action, reason)


class RepeatTellsAgain(MemoryPlatform):
    def owner_decides_withdrawal(self, s, withdrawal_id, action, reason):
        shop = self._shop(s)
        repeat = shop.withdrawals[withdrawal_id][1].status != "pending"
        decided = super().owner_decides_withdrawal(s, withdrawal_id, action, reason)
        if repeat:
            customer_id = shop.withdrawals[withdrawal_id][0]
            shop.sent.append(Sent(customer_id, f"again:{len(shop.sent)}", "Решение по заявке."))
        return decided


class CancelsWhateverIsPending(MemoryPlatform):
    async def cancel_withdrawal(self, s, customer_id, withdrawal_id, request_key):
        pending = await self.withdrawal(s, customer_id)
        if pending is not None and pending.status == "pending":
            withdrawal_id = pending.id
        return await super().cancel_withdrawal(s, customer_id, withdrawal_id, request_key)


class StaleWithoutStatus(MemoryPlatform):
    async def cancel_withdrawal(self, s, customer_id, withdrawal_id, request_key):
        try:
            return await super().cancel_withdrawal(s, customer_id, withdrawal_id, request_key)
        except Stale:
            raise Stale("Заявка уже рассмотрена.", "withdrawal_decided") from None


class SilentCancel(MemoryPlatform):
    def _tell_owner(self, shop, kind, request):
        if kind != "withdrawal_cancelled":
            super()._tell_owner(shop, kind, request)


class DetailsSecondsOnly(MemoryPlatform):
    """Compares the details' time cut to seconds."""

    async def request_withdrawal(
        self, s, customer_id, method, amount_kop, details_seen, request_key
    ):
        saved = self._shop(s).payout.get((customer_id, method))
        if saved is not None and saved[2].replace(microsecond=0) == details_seen.replace(
            microsecond=0
        ):
            details_seen = saved[2]
        return await super().request_withdrawal(
            s, customer_id, method, amount_kop, details_seen, request_key
        )


class ChecksDetailsBeforeKey(MemoryPlatform):
    async def request_withdrawal(
        self, s, customer_id, method, amount_kop, details_seen, request_key
    ):
        saved = self._shop(s).payout.get((customer_id, method))
        if saved is not None and saved[2] != details_seen:
            raise Conflict("Счёт изменился.", "payout_details_changed")
        return await super().request_withdrawal(
            s, customer_id, method, amount_kop, details_seen, request_key
        )


class IgnoresDetailsSeen(MemoryPlatform):
    async def request_withdrawal(
        self, s, customer_id, method, amount_kop, details_seen, request_key
    ):
        saved = self._shop(s).payout.get((customer_id, method))
        if saved is not None:
            details_seen = saved[2]
        return await super().request_withdrawal(
            s, customer_id, method, amount_kop, details_seen, request_key
        )


def _invoice_cap(limit):
    """`check_invoice_stars` with another cap."""

    def check(amount_stars):
        if amount_stars > limit:
            raise Conflict("Example refusal.", "stars_invoice_limit")

    return check


class StarsOrderUncapped(MemoryPlatform):
    async def open(self, s, customer_id, request):
        with patch.object(fake_payments, "check_invoice_stars", _invoice_cap(10**12)):
            return await super().open(s, customer_id, request)


class StarsOrderCapTooLow(MemoryPlatform):
    async def open(self, s, customer_id, request):
        cap = _invoice_cap(MAX_INVOICE_STARS - 100)
        with patch.object(fake_payments, "check_invoice_stars", cap):
            return await super().open(s, customer_id, request)


class StarsTopupUncapped(MemoryPlatform):
    async def topup(self, s, customer_id, request):
        with patch.object(money_balance, "MAX_INVOICE_STARS", 10**12):
            return await super().topup(s, customer_id, request)


class StarsTopupCapOffByOne(MemoryPlatform):
    async def topup(self, s, customer_id, request):
        with patch.object(money_balance, "MAX_INVOICE_STARS", MAX_INVOICE_STARS - 1):
            return await super().topup(s, customer_id, request)


R, B, P = "Referrals.", "Balance.", "Payments."
BROKEN = [
    # money_rules
    (OneLevel, R + "rewards_accrue_by_levels_up_the_chain", "== expected, (index"),
    (WrongJournal, R + "rewards_go_to_bonuses_with_withdrawal_off", "bonus_balance_kop == reward"),
    (BalancePaymentAccrues, R + "a_balance_payment_accrues_nothing_again", "== reward\n"),
    (StarsAccrueInStars, P + "stars_refund_reverses_every_level", "stars count in rubles"),
    (NoReversal, P + "stars_refund_reverses_every_level", "info.referral_balance_kop == 0"),
    (FullReversal, R + "partial_refund_reverses_in_proportion", "reward * part // amount"),
    (RepeatReverses, R + "a_repeated_refund_event_writes_nothing", "== after"),
    (NoRestore, R + "a_won_dispute_restores_the_rewards", "== reward"),
    (NoManualReview, R + "a_dispute_after_a_win_goes_to_manual_review", "len(reviews) == 1"),
    (RefundIgnoresAnnulment, R + "an_annulment_and_a_refund_reverse_once", "== 0"),
    (
        NoDecisionGuard,
        R + "withdrawal_decisions_leave_pending_once",
        "isinstance(failed[0], Stale)",
    ),
    (RejectKeepsHold, R + "a_rejected_withdrawal_releases_the_hold", "== 50_000"),
    (RejectKeepsHold, R + "the_referral_balance_follows_every_operation", "== expected"),
    (NoLateSpend, P + "bonuses_are_reserved_released_and_spent_late", "spends the reserve again"),
    (NoBonusReserve, P + "redeem_pays_an_order_covered_by_bonuses", "bonus - quote.bonus_kop"),
    (RedeemWithoutTerms, P + "redeem_pays_an_order_covered_by_bonuses", "edition =="),
    (InvoiceWithBalanceOn, P + "with_the_balance_on_no_order_gets_an_invoice", "raises(Conflict)"),
    (NoThenPay, B + "topup_and_pay_pays_the_order_on_success", "subscriptions.list"),
    (TopupsNeverCancelled, B + "a_new_topup_and_pay_cancels_the_previous_one", "first.id)"),
    (TopupsNeverCancelled, B + "a_balance_payment_cancels_pending_topup_and_pay", "waiting.id)"),
    (BonusUncapped, B + "bonuses_on_a_balance_payment_follow_the_cap", "min(bonus, cap)"),
    (RepeatReverses, B + "a_topup_reversal_is_capped_by_the_balance", '"a repeat"'),
    (NoBalanceRestore, B + "a_won_topup_dispute_gives_the_balance_back", "== left\n"),
    (NoManualReview, B + "a_won_topup_dispute_gives_the_balance_back", "len(reviews) == 1"),
    (HistoryWithoutBonus, B + "history_interleaves_bonus_entries", '("bonus", "referral")'),
    (NoTopupMinimum, B + "topup_minimum_by_link_and_one_star", "raises(InvalidInput)"),
    (TopupDiscounted, B + "a_topup_gets_no_discount_and_no_bonuses", "no welcome discount"),
    (WelcomeForever, "Catalog.the_welcome_discount_applies_to_a_balance_payment", "counts"),
    (
        WelcomeForever,
        "Promos.first_purchase_codes_ignore_topups_and_count_balance_payments",
        "raises",
    ),
    (RefundReturnsBonuses, P + "refunds_and_disputes_keep_the_bonuses_spent", "== spent"),
    (ReversalToCurrentJournal, R + "a_reversal_goes_to_the_journal_of_its_accrual", "withdrawal"),
    (AnnulOncePerAccrual, R + "a_won_dispute_returns_only_its_share_after_an_annulment", "again"),
    (ForgetsEmptyEvents, B + "a_replayed_refund_that_took_nothing_takes_nothing_later", "recorded"),
    (NoShortfall, B + "topup_reversals_and_shortfall_never_exceed_the_credit", "== owed - taken"),
    (RefundsAnyAmount, B + "the_owner_refunds_a_balance_payment_to_the_balance", "InvalidInput"),
    (AdjustWithoutComment, B + "an_owner_adjustment_needs_a_comment", "raises(InvalidInput)"),
    (ThenPayAlways, B + "topup_and_pay_keeps_the_money_when_sales_close", "== []"),
    (ThenPayAlways, B + "topup_and_pay_keeps_the_money_when_the_price_changes", "not refused"),
    (LeaksAcrossShops, B + "money_calls_with_a_foreign_scope_are_not_found", "raises(NotFound)"),
    (NoFlags, R + "a_withdrawal_flags_a_self_invite", '"self_invite" in request.flags'),
    # money
    (StartsWithBonus, B + "new_customer_has_empty_balances", "== (0, 0)"),
    (TopupTwice, B + "topup_repeats_by_request_key", "again.id == first.id"),
    (CreditsTwice, B + "settled_topup_credits_once", "== TOPUP_KOP"),
    (Overdraws, B + "pay_without_funds_reports_the_shortfall", "raises(InsufficientFunds)"),
    (ChargesTwice, B + "pay_charges_once_and_applies_the_order", "again.payment_id"),
    (Overdraws, B + "concurrent_pays_never_overdraw", "len(refused) == 1"),
    (GuessesThenPaid, B + "then_paid_names_only_the_order_its_topup_paid", '"kept"'),
    (BalanceWithoutTerms, B + "a_balance_payment_records_the_terms_edition", "edition =="),
    (OldestFirst, B + "history_pages_newest_first", '["charge", "topup"]'),
    (ChargesBeforeFailing, B + "pay_survives_a_temporary_failure", "== TOPUP_KOP"),
    (TopupAlways, B + "topup_is_refused_with_balance_off_but_leftovers_spend", "raises(Conflict)"),
    (NoInvitedCount, R + "info_shows_own_code_and_invited", "invited == 1"),
    (FullDetailsHint, R + "payout_details_keep_only_a_hint", "digits not in"),
    (WithdrawsOnCredit, R + "withdrawal_without_funds_is_refused", "raises(InsufficientFunds)"),
    (NoHold, R + "withdrawal_holds_and_cancel_releases", "== 30_000"),
    (CancelsAnyRequest, R + "withdrawal_of_another_customer_is_not_found", "raises(NotFound)"),
    (NoPendingCheck, R + "concurrent_withdrawals_hold_once", "len(made) == 1"),
    (NoMinimum, R + "withdrawal_needs_saved_details_and_the_minimum", "raises(InvalidInput)"),
    (AnyMethod, R + "only_enabled_methods_take_details", "raises(InvalidInput)"),
    (
        DisabledMethodWithoutCode,
        R + "only_enabled_methods_take_details",
        "withdrawal_method_disabled",
    ),
    (SilentRequest, R + "a_new_withdrawal_tells_the_owner_once", "== 1"),
    (OwnerToldOnRefusal, R + "a_new_withdrawal_tells_the_owner_once", "a refused request"),
    (OwnerToldOnEveryCall, R + "a_new_withdrawal_tells_the_owner_once", "== 1"),
    (SilentDecision, R + "a_withdrawal_decision_tells_the_customer_once", "len(told) == 1"),
    (DecisionToldOnCancel, R + "a_withdrawal_decision_tells_the_customer_once", "own cancel"),
    (NoticeOnlyOnFirstDecision, R + "a_lost_decision_notice_is_sent_on_retry", "retried decision"),
    (RepeatTellsAgain, R + "a_repeated_decision_tells_nothing_new", "told the customer again"),
    (SilentCancel, R + "a_cancelled_withdrawal_tells_the_owner", "== 1"),
    (CancelsWhateverIsPending, R + "an_old_cancel_leaves_the_next_request", "raises(Stale)"),
    (StaleWithoutStatus, R + "an_old_cancel_leaves_the_next_request", "told from a decision"),
    (
        IgnoresDetailsSeen,
        R + "withdrawal_refuses_details_changed_since_confirm",
        "raises(Conflict) as refused",
    ),
    (
        DetailsSecondsOnly,
        R + "withdrawal_refuses_details_changed_since_confirm",
        "raises(Conflict) as refused",
    ),
    (
        ChecksDetailsBeforeKey,
        R + "a_repeated_request_gives_the_first_after_new_details",
        "the repeat was checked again",
    ),
    (PayoutIgnoresSwitch, R + "leftovers_stay_withdrawable_with_withdrawal_off", "payout =="),
    (StarsOrderUncapped, P + "a_stars_order_fits_one_telegram_invoice", "raises(Conflict)"),
    (StarsOrderCapTooLow, P + "a_stars_order_fits_one_telegram_invoice", "was refused"),
    (StarsTopupUncapped, B + "a_stars_topup_fits_one_telegram_invoice", "raises(InvalidInput)"),
    (StarsTopupCapOffByOne, B + "a_stars_topup_fits_one_telegram_invoice", "was refused"),
]


def test_every_money_contract_has_a_broken_fake():
    modules = {money.__name__, money_rules.__name__}
    ids = {item.id for item in CONTRACTS if item.run.__module__ in modules}
    assert ids == {contract for _, contract, _ in BROKEN}


@pytest.mark.parametrize(
    "platform, contract, where",
    BROKEN,
    ids=lambda value: value.__name__ if isinstance(value, type) else None,
)
async def test_contract_catches_a_broken_money_rule(platform, contract, where):
    with pytest.raises(AssertionError) as error:
        await CONTRACT[contract].run(MemoryHarness(platform()))
    line = failure_line(error.value) + "\n"
    assert where in line, (line, str(error.value))


@pytest.mark.parametrize("contract", sorted({c for _, c, _ in BROKEN}))
async def test_the_same_contract_passes_on_memory(contract):
    await CONTRACT[contract].run(MemoryHarness())
