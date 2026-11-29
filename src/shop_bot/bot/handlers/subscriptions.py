import asyncio
from io import BytesIO

import qrcode
from aiogram import F, Router, types
from aiogram.types import BufferedInputFile

from shop_bot.bot import keyboards
from shop_bot.bot.common import registration_required
from shop_bot.bot.texts import get_key_info_text
from shop_bot.core.exceptions import ServiceError
from shop_bot.core.time import parse_date
from shop_bot.db.settings import get_setting
from shop_bot.db.subscriptions import get_key_by_id, get_user_keys
from shop_bot.services import subscriptions


def qr_png(value: str) -> bytes:
    bio = BytesIO()
    qrcode.make(value).save(bio, "PNG")
    return bio.getvalue()


def get_router():
    router = Router()

    @router.callback_query(F.data == "get_trial")
    @registration_required
    async def trial(callback: types.CallbackQuery):
        await callback.answer()
        await callback.message.edit_text(
            f"Отлично! Создаю для вас бесплатный ключ на {get_setting('trial_duration_days')} дня..."
        )
        await subscriptions.create_trial(callback.from_user.id)
        from shop_bot.bot.notifications import deliver_pending

        await deliver_pending(callback.bot)

    @router.callback_query(F.data.regexp(r"^show_key_\d+$"))
    @registration_required
    async def show_key(callback: types.CallbackQuery):
        await callback.answer()
        key_id = int(callback.data.removeprefix("show_key_"))
        key = get_key_by_id(key_id)
        if not key or key["user_id"] != callback.from_user.id:
            raise ServiceError("❌ Ошибка: ключ не найден.")
        details = await subscriptions.subscription_details(key)
        keys = get_user_keys(callback.from_user.id)
        number = next(i + 1 for i, k in enumerate(keys) if k["key_id"] == key_id)
        # Refresh expiry after synchronization.
        key = get_key_by_id(key_id)
        await callback.message.edit_text(
            get_key_info_text(
                number,
                parse_date(key["expiry_date"]),
                parse_date(key["created_date"]),
                details["subscription_url"],
            ),
            reply_markup=keyboards.create_key_info_keyboard(key_id),
        )

    @router.callback_query(F.data.regexp(r"^show_qr_\d+$"))
    @registration_required
    async def show_qr(callback: types.CallbackQuery):
        await callback.answer("Генерирую QR-код...")
        key = get_key_by_id(int(callback.data.removeprefix("show_qr_")))
        if not key or key["user_id"] != callback.from_user.id:
            raise ServiceError("❌ Ошибка: ключ не найден.")
        details = await subscriptions.subscription_details(key)
        png = await asyncio.to_thread(qr_png, details["subscription_url"])
        await callback.message.answer_photo(BufferedInputFile(png, filename="vpn_qr.png"))

    @router.callback_query(F.data.regexp(r"^howto_vless(?:_\d+)?$"))
    @registration_required
    async def instructions(callback: types.CallbackQuery):
        await callback.answer()
        urls = {
            name: get_setting(name)
            for name in ("android_url", "ios_url", "windows_url", "linux_url")
        }
        key_id = callback.data.removeprefix("howto_vless").lstrip("_")
        markup = (
            keyboards.create_howto_vless_keyboard_key(**urls, key_id=int(key_id))
            if key_id
            else keyboards.create_howto_vless_keyboard(**urls)
        )
        await callback.message.edit_text(
            "Выберите вашу платформу для инструкции по подключению VLESS:", reply_markup=markup
        )

    return router
