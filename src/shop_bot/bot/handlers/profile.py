import logging

from aiogram import F, Router, html, types

from shop_bot.bot import keyboards
from shop_bot.bot.common import (
    registration_required,
)
from shop_bot.bot.texts import (
    VPN_INACTIVE_TEXT,
    VPN_NO_DATA_TEXT,
    get_profile_text,
    get_vpn_active_text,
)
from shop_bot.core.time import parse_date, utcnow
from shop_bot.db.repositories import get_user
from shop_bot.db.subscriptions import get_user_keys

logger = logging.getLogger(__name__)


def get_router():
    user_router = Router()

    @user_router.callback_query(F.data == "show_profile")
    @registration_required
    async def profile_handler_callback(callback: types.CallbackQuery):
        await callback.answer()
        user_id = callback.from_user.id
        user_db_data = get_user(user_id)
        user_keys = get_user_keys(user_id)
        if not user_db_data:
            await callback.answer("Не удалось получить данные профиля.", show_alert=True)
            return
        username = html.bold(html.quote(user_db_data.get("username") or "Пользователь"))
        total_spent, total_months = (
            user_db_data.get("total_spent", 0),
            user_db_data.get("total_months", 0),
        )
        now = utcnow()
        active_keys = [
            key
            for key in user_keys
            if parse_date(key["expiry_date"]) > now and key["status"] == "ACTIVE"
        ]
        if active_keys:
            latest_key = max(active_keys, key=lambda k: parse_date(k["expiry_date"]))
            latest_expiry_date = parse_date(latest_key["expiry_date"])
            time_left = latest_expiry_date - now
            vpn_status_text = get_vpn_active_text(time_left.days, time_left.seconds // 3600)
        elif user_keys:
            vpn_status_text = VPN_INACTIVE_TEXT
        else:
            vpn_status_text = VPN_NO_DATA_TEXT
        final_text = get_profile_text(username, total_spent, total_months, vpn_status_text)
        await callback.message.edit_text(
            final_text, reply_markup=keyboards.create_back_to_menu_keyboard()
        )

    return user_router
