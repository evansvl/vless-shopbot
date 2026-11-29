"""Claim and provision trial access through the durable order flow."""

import uuid

from shop_bot.core.asyncio import run_sync
from shop_bot.core.exceptions import ServiceError
from shop_bot.db import catalog, provisioning
from shop_bot.db import trials as trial_repo
from shop_bot.db.settings import get_setting
from shop_bot.services.subscriptions.fulfillment import fulfill


async def create_trial(telegram_id):
    if get_setting("trial_enabled") != "true":
        raise ServiceError("Пробный период недоступен.")
    plans = catalog.get_plans()
    if not plans:
        raise ServiceError("В данный момент нет доступных серверов для создания пробного ключа.")
    try:
        days = int(get_setting("trial_duration_days") or "3")
        if not 1 <= days <= 36500:
            raise ValueError
    except (ValueError, TypeError):
        raise ServiceError("Пробный период временно недоступен. Обратитесь в поддержку.") from None
    order_id = await run_sync(
        trial_repo.create_trial_order,
        telegram_id,
        plans[0],
        days,
        str(uuid.uuid4()),
    )
    await fulfill(order_id)
    return (await run_sync(provisioning.get_operation, order_id))["subscription_id"]
