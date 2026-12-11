"""The configured one-time trial uses the same durable entitlement/provisioning path."""

from sqlalchemy import select

from shop_bot.db.settings import get_setting
from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.admin_operations import AdminOperations
from vless_shopbot_infrastructure.db import Product, Setting, Subscription


def claim(runtime, account_id):
    if get_setting("trial_enabled") != "true":
        raise DomainError("trial_disabled", "Пробный период отключён.", 409)
    days = int(get_setting("trial_duration_days") or "3")
    with runtime.db.transaction() as session:
        marker = session.get(Setting, "trial:" + str(account_id))
        if marker:
            terms = marker.value
        else:
            product = session.scalar(
                select(Product)
                .where(Product.available.is_(True), Product.internal_squad_uuid.is_not(None))
                .order_by(Product.tier_level, Product.id)
                .limit(1)
            )
            if not product:
                raise DomainError(
                    "trial_unavailable",
                    "Пробный период пока недоступен. Обратитесь в поддержку.",
                    409,
                )
            terms = {"product_id": product.id, "devices": product.included_devices, "days": days}
    owner = runtime.web.actor()

    def eligible(session, account):
        runtime.commerce.legal.require_current(session, account)
        if (
            session.scalar(select(Subscription.id).where(Subscription.account_id == account.id))
            or session.get(Setting, "trial-used:" + str(account.id))
            or session.get(Setting, "promo_trial:" + str(account.id))
        ):
            raise DomainError(
                "trial_used", "Пробный период уже использован или у вас есть подписка.", 409
            )
        existing = session.get(Setting, "trial:" + str(account.id))
        if existing and existing.value != terms:
            raise DomainError("trial_changed", "Пробный период уже обрабатывается.", 409)
        if not existing:
            session.add(Setting(key="trial:" + str(account.id), value=terms))

    return AdminOperations(runtime.commerce, runtime.settings).grant(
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
