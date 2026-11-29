"""Provision paid access and recover interrupted payment fulfillment."""

import asyncio
import json
import logging
import sqlite3

from shop_bot.core.asyncio import run_sync
from shop_bot.core.exceptions import ProvisioningError, ServiceError
from shop_bot.core.time import parse_date
from shop_bot.db import commerce, provisioning
from shop_bot.db.subscriptions import get_key_by_id
from shop_bot.integrations.payments import PROVIDERS
from shop_bot.integrations.remnawave.exceptions import RemnawaveError
from shop_bot.integrations.remnawave.models import UserAccess
from shop_bot.services.subscriptions import operations, runtime

log = logging.getLogger(__name__)


async def fulfill(order_id):
    async with runtime.operation_lock():
        order = await run_sync(commerce.get_order, order_id)
        if order["status"] == "fulfilled":
            return
        if order["provider"] not in (*PROVIDERS, "trial"):
            raise ServiceError("Способ оплаты недоступен.")
        if order["status"] not in ("paid", "failed", "provisioning"):
            raise ServiceError("Оплата ещё не подтверждена.")
        try:
            async with runtime.remote_client() as client:
                metadata = json.loads(order["metadata"])
                remote_expiry = None
                if metadata["action"] == "extend":
                    key = get_key_by_id(metadata["key_id"])
                    if not key or not key["remnawave_user_id"]:
                        raise ServiceError("Ключ требует переноса.")
                    remote_expiry = (await client.get_user(key["remnawave_user_id"])).expire_at
                operation = await run_sync(operations.prepare, order, remote_expiry)
                if not await run_sync(commerce.set_payment_state, order_id, "provisioning"):
                    raise ServiceError("Платёж требует сверки. Обратитесь в поддержку.")
                plan = json.loads(operation["plan_snapshot"])
                access = UserAccess(
                    expireAt=parse_date(operation["target_expiry"]),
                    trafficLimitBytes=plan["traffic_limit_bytes"],
                    hwidDeviceLimit=plan["device_limit"],
                    activeInternalSquads=json.loads(plan["internal_squads"]),
                )
                if (
                    metadata["action"] == "extend"
                    and key.get("desired_status") == "DISABLED"
                    and key["access_revision"] != operation["access_revision"]
                ):
                    # A later admin revoke wins over an earlier interrupted renewal.
                    access.status = "DISABLED"
                remote = await client.find_user(operation["remote_username"])
                if remote:
                    if metadata["action"] == "new" and remote.telegram_id != order["telegram_id"]:
                        raise ProvisioningError("Владелец Remnawave не совпадает.")
                    if (
                        remote.telegram_id is not None
                        and remote.telegram_id != order["telegram_id"]
                    ):
                        raise ProvisioningError("Владелец Remnawave не совпадает.")
                    expected_id = operation["remote_id"]
                    if metadata["action"] == "extend":
                        expected_id = key["remnawave_user_id"]
                    if expected_id is not None and remote.id != expected_id:
                        raise ProvisioningError("Идентификатор Remnawave изменился.")
                    # Never rewind an extension applied outside the commerce application.
                    access.expire_at = max(access.expire_at, remote.expire_at)
                    await run_sync(provisioning.bind_operation, order_id, remote.id)
                    remote = await client.update_user(remote.id, access)
                elif metadata["action"] == "extend":
                    raise ProvisioningError(
                        "Пользователь Remnawave не найден. Обратитесь в поддержку."
                    )
                else:
                    remote = await client.create_user(
                        operation["remote_username"], order["telegram_id"], access
                    )
                await run_sync(provisioning.bind_operation, order_id, remote.id)
                subscription_id = await run_sync(operations.finish, order, operation, remote)
                log.info(
                    "operation=fulfill payment_id=%s telegram_id=%s remnawave_user_id=%s local_user_id=%s subscription_id=%s",
                    order_id,
                    order["telegram_id"],
                    remote.id,
                    order["local_user_id"],
                    subscription_id,
                )
        except (
            RemnawaveError,
            ServiceError,
            ValueError,
            TypeError,
            KeyError,
            sqlite3.Error,
            ArithmeticError,
        ) as exc:
            await run_sync(commerce.set_payment_state, order_id, "failed", type(exc).__name__)
            log.warning(
                "operation=fulfill payment_id=%s error_type=%s", order_id, type(exc).__name__
            )
            raise ProvisioningError(
                "Не удалось выдать ключ. Оплата сохранена; запрос будет повторён автоматически."
            ) from None


async def recover_payments():
    ids = await run_sync(commerce.recoverable_orders, (*PROVIDERS, "trial"))
    for order_id in ids:
        try:
            await fulfill(order_id)
        except ServiceError:
            log.warning("operation=recover payment_id=%s deferred=true", order_id)
        await asyncio.sleep(0)
