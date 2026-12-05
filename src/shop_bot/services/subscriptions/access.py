"""Read, synchronize, revoke and relink existing subscriptions."""

from shop_bot.core.asyncio import run_sync
from shop_bot.core.exceptions import ServiceError
from shop_bot.db import subscriptions as subscription_repo
from shop_bot.db.subscriptions import get_key_by_id
from shop_bot.integrations.remnawave.exceptions import RemnawaveError
from shop_bot.services.subscriptions import runtime


async def subscription_details(key):
    if not key["remnawave_user_id"]:
        raise ServiceError("Ключ требует переноса в Remnawave. Обратитесь в поддержку.")
    try:
        async with runtime.operation_lock():
            key = await run_sync(get_key_by_id, key["key_id"])
            async with runtime.remote_client() as client:
                if key.get("desired_status") == "DISABLED":
                    await client.set_enabled(key["remnawave_user_id"], False)
                user = await client.get_user(key["remnawave_user_id"])
            await run_sync(subscription_repo.update_remote_state, key["key_id"], user)
        return {"subscription_url": str(user.subscription_url)}
    except RemnawaveError:
        raise ServiceError("Не удалось получить данные ключа. Попробуйте позже.") from None


async def revoke_user(telegram_id):
    from shop_bot.port.context import current

    if application := current():

        def suspend():
            for subscription in application.web.keys(telegram_id):
                application.admin.subscription_operation(
                    application.web.actor(),
                    subscription["key_id"],
                    "suspend",
                    "Отключение через панель администратора",
                )

        await run_sync(suspend)
        return
    from shop_bot.db.subscriptions import get_user_keys

    async with runtime.operation_lock():
        await run_sync(subscription_repo.request_disabled_for_user, telegram_id)
        async with runtime.remote_client() as client:
            for key in get_user_keys(telegram_id):
                if not key["remnawave_user_id"]:
                    continue
                await client.set_enabled(key["remnawave_user_id"], False)
                await run_sync(subscription_repo.set_disabled, key["key_id"])


async def relink_subscription(key_id: int, remote_id: int):
    from shop_bot.port.context import current

    if current():
        raise ServiceError(
            "Для подписки используйте синхронизацию в меню администратора. Импорт внешних подписок требует проверки владельца."
        )
    async with runtime.operation_lock():
        key = get_key_by_id(key_id)
        if not key or key["remnawave_user_id"]:
            raise ServiceError("Выберите существующий ключ, требующий переноса.")
        async with runtime.remote_client() as client:
            remote = await client.get_user(remote_id)
            if remote.telegram_id is not None and remote.telegram_id != key["user_id"]:
                raise ServiceError(
                    "Telegram ID пользователя Remnawave не совпадает с владельцем ключа."
                )
        await run_sync(subscription_repo.relink, key_id, remote)
