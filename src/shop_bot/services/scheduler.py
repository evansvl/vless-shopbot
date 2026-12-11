import asyncio
import logging

from shop_bot.bot.notifications import deliver_pending
from shop_bot.core.asyncio import run_sync
from shop_bot.db.subscriptions import get_all_keys
from shop_bot.services.notifications import queue_expiry_notifications
from shop_bot.services.payment_recovery import recover_invoices
from shop_bot.services.subscriptions import recover_payments, subscription_details

log = logging.getLogger(__name__)


async def _repeat(operation, interval):
    while True:
        try:
            await operation()
        except Exception as exc:
            log.error(
                "operation=scheduler task=%s error_type=%s", operation.__name__, type(exc).__name__
            )
        await asyncio.sleep(interval)


async def run_scheduler(controller):
    async def synchronize():
        for key in await run_sync(get_all_keys):
            if not key["remnawave_user_id"]:
                continue
            try:
                await subscription_details(key)
            except Exception as exc:
                log.warning(
                    "operation=sync subscription_id=%s error_type=%s",
                    key["key_id"],
                    type(exc).__name__,
                )

    async def notifications():
        try:
            await run_sync(queue_expiry_notifications)
        finally:
            if bot := controller.get_bot_instance():
                await deliver_pending(bot)

    # Remote outages cannot delay the notification queue or the other workers.
    tasks = [
        asyncio.create_task(_repeat(op, interval))
        for op, interval in (
            (recover_payments, 30),
            (recover_invoices, 30),
            (synchronize, 300),
            (notifications, 30),
        )
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
