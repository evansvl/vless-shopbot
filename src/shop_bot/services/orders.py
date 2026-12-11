import sqlite3
import uuid
from decimal import Decimal

from shop_bot.core.exceptions import ServiceError
from shop_bot.db import catalog, commerce, repositories
from shop_bot.db.settings import get_setting
from shop_bot.db.subscriptions import get_key_by_id
from shop_bot.integrations.payments import PROVIDERS


def price_for_user(user: dict, plan: dict) -> Decimal:
    price = Decimal(str(plan["price"]))
    if (
        get_setting("enable_referrals") == "true"
        and user.get("referred_by")
        and not user["total_spent"]
    ):
        try:
            discount = Decimal(get_setting("referral_discount") or "0")
            if not discount.is_finite() or not 0 <= discount < 100:
                raise ValueError
        except (ValueError, ArithmeticError):
            raise ServiceError("Некорректная настройка скидки. Обратитесь в поддержку.") from None
        price -= (price * discount / 100).quantize(Decimal(".01"))
    return price.quantize(Decimal(".01"))


def create_order(
    telegram_id: int,
    plan_id: int,
    action: str,
    key_id: int,
    provider: str,
    email=None,
    checkout_key=None,
    provider_context=None,
):
    if provider not in PROVIDERS:
        raise ServiceError("Способ оплаты недоступен.")
    if checkout_key and (existing := commerce.checkout_order(checkout_key, telegram_id)):
        if existing["provider"] != provider:
            raise ServiceError("Способ оплаты уже выбран.")
        return existing
    user = repositories.get_user(telegram_id)
    plan = catalog.get_plan_by_id(plan_id)
    if not user or user["is_banned"] or not plan or not plan["enabled"]:
        raise ServiceError("Тариф недоступен.")
    if action not in ("new", "extend"):
        raise ServiceError("Неверное действие.")
    if action == "extend":
        key = get_key_by_id(key_id)
        if not key or key["user_id"] != telegram_id or not key["remnawave_user_id"]:
            raise ServiceError("Ключ не найден или требует переноса. Обратитесь в поддержку.")
    amount = price_for_user(user, plan)
    if not amount.is_finite() or amount <= 0:
        raise ServiceError("Некорректная цена тарифа.")
    order_id = str(uuid.uuid4())
    metadata = dict(plan=plan, action=action, key_id=key_id, customer_email=email)
    try:
        commerce.insert_order(
            order_id,
            user["id"],
            provider,
            int(amount * 100),
            metadata,
            checkout_key=checkout_key,
            provider_context=provider_context,
        )
    except sqlite3.IntegrityError:
        existing = commerce.checkout_order(checkout_key, telegram_id) if checkout_key else None
        if not existing:
            raise
        if existing["provider"] != provider:
            raise ServiceError("Способ оплаты уже выбран.") from None
        return existing
    return commerce.get_order(order_id)
