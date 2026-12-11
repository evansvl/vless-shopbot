"""Application commerce keeps gateway transport outside Telegram and domain accounting."""

from sqlalchemy import select

from shop_bot.integrations.payments.common import Invoice
from shop_bot.port.models import Checkout
from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.commerce import Commerce as CustomerCommerce
from vless_shopbot_infrastructure.db import Block, Payment, now
from vless_shopbot_infrastructure.legal import Legal


class WebsiteLegal(Legal):
    def status_in(self, session, account):
        state = super().status_in(session, account)
        if not state["configured"]:
            # Existing installations permit browsing/purchasing without optional legal links.
            # This is an explicit policy, not a fabricated recorded consent.
            return state | {"accepted": True, "missing": []}
        return state

    def require_current(self, session, account):
        if self.current(session)["configured"]:
            super().require_current(session, account)


class Commerce(CustomerCommerce):
    payments = None
    trial_runtime = None

    def panel_naming(self, session, account, sub):
        """Name, tag and description of a new panel user by spec 5.4 (row 2.5).

        Provisioning calls it when it creates the binding of a subscription that has no panel
        user yet; the name is reserved in `rw_username` in the caller's transaction.
        """
        from shop_bot.standalone.panel import new_user_naming_in

        bot = getattr(self.public_settings, "telegram_bot_username", None)
        return new_user_naming_in(session, account, sub, bot)

    def _help_center(self, session):
        from shop_bot.db.settings import get_setting

        result = super()._help_center(session)
        result["faq"] = [
            item for item in result["faq"] if item["id"] not in {"recurring", "one_click"}
        ]
        for item in result["faq"]:
            if item["id"] == "purchase":
                item.update(
                    title="Покупка подписки",
                    body="Откройте каталог, выберите тариф и срок, затем проверьте сумму и оплатите заказ. Статус доступен в истории платежей.",
                )
            if item["id"] == "promos":
                item["body"] = item["body"].split("При автопродлении")[0].rstrip()
        result["custom_faq"] = list(result.get("custom_faq", []))
        for key, title in (("about_text", "О проекте"), ("support_text", "Поддержка")):
            if body := get_setting(key):
                result["custom_faq"].append(
                    {
                        "id": "site_" + key,
                        "question": title,
                        "answer": [{"type": "text", "text": body[:4000]}],
                    }
                )
        return result

    def catalog(self):
        from shop_bot.db.settings import get_setting

        return super().catalog() | {"trial_enabled": get_setting("trial_enabled") == "true"}

    def trial(self, account_id):
        from shop_bot.port.trials import claim

        return claim(self.trial_runtime, account_id)

    def _account(self, session, account_id, lock=False, *, customer=True):
        account = super()._account(session, account_id, lock, customer=customer)
        if customer and session.scalar(
            select(Block.id).where(
                Block.context == "account:" + str(account.id),
                Block.revoked_at.is_(None),
                Block.ends_at > now(),
            )
        ):
            raise DomainError("account_blocked", "Доступ ограничен администратором.", 403)
        return account

    @property
    def legal(self):
        return WebsiteLegal(self)

    def create_order(self, account_id, quote_id, idempotency_key, source="site"):
        order = super().create_order(account_id, quote_id, idempotency_key, source)
        self.payments.create(order["id"])
        return self.order(account_id, order["id"])

    def validate_payment_in(self, session, order, fact):
        checkout = session.scalar(select(Checkout).where(Checkout.id == order.id).with_for_update())
        if (
            not checkout
            or checkout.review
            or checkout.state not in {"paid", "provisioning", "fulfilled"}
            or checkout.provider != fact.provider
            or checkout.external_id != fact.provider_id
            or checkout.context != fact.terminal
            or checkout.currency != fact.currency
        ):
            raise DomainError(
                "payment_review_required", "Подтверждение платежа требует сверки.", 409
            )

    def prepare_checkout_in(self, session, order, quote):
        from shop_bot.integrations.payments.common import minor

        provider = quote.snapshot["payment_method"]["id"]
        provider_amount, provider_currency = self.payments.provider_amount(
            provider, order.amount, order.currency
        )
        session.add(
            Checkout(
                id=order.id,
                provider=provider,
                context=self.payments.context(provider),
                amount_minor=minor(order.amount),
                currency=order.currency,
                provider_amount=provider_amount,
                provider_currency=provider_currency,
            )
        )
        session.flush()

    def _referral_rewards_in(self, s, a, o, payment_id, referral_percent):
        """Rewards by the levels of spec 4.14 instead of the one-level bonus (row 2.6).

        In `_fulfill`, which runs once per order on every path (the ports, the old webhook
        routes, recovery): withdrawal off pays bonuses as before, on the referral balance.
        """
        from shop_bot.standalone.referrals import accrue_order_in
        from shop_bot.standalone.settings import stored_shop_settings
        from vless_shopbot_infrastructure import commerce as engine

        accrue_order_in(s, a.id, o, stored_shop_settings(self.db), engine.now())

    def _refund_referrals_in(self, s, order, payment, operation_id, kind, amount):
        """A refund or chargeback recorded by `Billing.refund` reverses the rewards by levels in
        proportion, once per event (spec 4.14, row 2.6)."""
        from shop_bot.standalone.balance import kop_exact
        from shop_bot.standalone.referrals import order_event_in
        from vless_shopbot_infrastructure import commerce as engine

        checkout = s.get(Checkout, order.id)
        if checkout is not None and payment.provider_id != checkout.external_id:
            return  # a second charge of one invoice: the rewards came from the first one
        event = "dispute" if kind == "chargeback" else "refund"
        order_event_in(s, order.id, event, operation_id, kop_exact(amount), engine.now())

    def _paid_order_timing_in(self, session, order, quote, payment_id):
        checkout = session.get(Checkout, order.id)
        if checkout is None:
            return super()._paid_order_timing_in(session, order, quote, payment_id)
        payment = session.get(Payment, payment_id)
        return bool(
            not checkout.review
            and checkout.state in {"paid", "provisioning", "fulfilled"}
            and payment
            and payment.order_id == order.id
            and payment.provider == checkout.provider
            and payment.provider_id == checkout.external_id
            and payment.terminal == checkout.context
            and payment.currency == checkout.currency
            and payment.amount == order.amount
        )

    def _order_dto(self, order):
        from sqlalchemy.orm import object_session

        result = super()._order_dto(order)
        session = object_session(order)
        checkout = session.get(Checkout, order.id) if session else None
        if (
            checkout
            and checkout.url
            and not checkout.review
            and checkout.state in {"pending", "creating", "unknown"}
        ):
            # The URL was validated before committing an authenticated provider response.
            result["checkout_url"] = Invoice(checkout.external_id, checkout.url).url
        if checkout:
            result["provider_amount"] = checkout.provider_amount
            result["provider_currency"] = checkout.provider_currency
        return result
