from aiogram import F, Router, types

from shop_bot.bot.handlers import (
    admin,
    admin_menu,
    admin_tariffs,
    info,
    profile,
    purchase,
    referrals,
    start,
    subscriptions,
)


def get_user_router():
    router = Router()
    for module in (
        start,
        profile,
        admin_menu,
        admin_tariffs,
        admin,
        referrals,
        info,
        subscriptions,
    ):
        router.include_router(module.get_router())
    router.include_router(purchase.get_router())
    fallback = Router()

    @fallback.callback_query()
    async def stale_callback(callback: types.CallbackQuery):
        await callback.answer("Кнопка устарела. Откройте меню через /start.", show_alert=True)

    @fallback.message(F.text)
    async def unknown(message: types.Message):
        await message.answer(
            "Такой команды не существует. Попробуйте /start."
            if message.text.startswith("/")
            else "Я не понимаю эту команду. Пожалуйста, используйте кнопки меню."
        )

    router.include_router(fallback)
    return router
