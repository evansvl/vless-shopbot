import logging
from decimal import Decimal

from aiogram import F, Router, html, types
from aiogram.fsm.context import FSMContext

from shop_bot.bot.appearance import InlineKeyboardBuilder
from shop_bot.bot.common import is_admin, registration_required
from shop_bot.bot.states import WithdrawStates
from shop_bot.db.repositories import (
    get_referral_count,
    get_user,
)
from shop_bot.db.settings import get_setting
from shop_bot.services.referrals import request_withdrawal, resolve_withdrawal

logger = logging.getLogger(__name__)


def get_router():
    user_router = Router()

    @user_router.callback_query(F.data == "show_referral_program")
    @registration_required
    async def referral_program_handler(callback: types.CallbackQuery):
        await callback.answer()
        user_id = callback.from_user.id
        user_data = get_user(user_id)
        bot_username = (await callback.bot.get_me()).username

        referral_link = f"https://t.me/{bot_username}?start=ref_{user_id}"
        referral_count = get_referral_count(user_id)
        balance = user_data.get("referral_balance", 0)

        text = (
            "🤝 <b>Реферальная программа</b>\n\n"
            "Приглашайте друзей и получайте вознаграждение с <b>каждой</b> их покупки!\n\n"
            f"<b>Ваша реферальная ссылка:</b>\n<code>{referral_link}</code>\n\n"
            f"<b>Приглашено пользователей:</b> {referral_count}\n"
            f"<b>Ваш баланс:</b> {balance:.2f} RUB"
        )

        builder = InlineKeyboardBuilder()
        if balance >= Decimal(get_setting("minimum_withdrawal") or 100):
            builder.button(text="💸 Оставить заявку на вывод", callback_data="withdraw_request")
        builder.button(text="⬅️ Назад", callback_data="back_to_main_menu")
        await callback.message.edit_text(text, reply_markup=builder.as_markup())

    @user_router.callback_query(F.data == "withdraw_request")
    @registration_required
    async def withdraw_request_handler(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        await callback.message.edit_text(
            "Пожалуйста, отправьте ваши реквизиты для вывода (номер карты или номер телефона и банк):"
        )
        await state.set_state(WithdrawStates.waiting_for_details)

    @user_router.message(WithdrawStates.waiting_for_details)
    @registration_required
    async def process_withdraw_details(message: types.Message, state: FSMContext):
        user_id = message.from_user.id
        user = get_user(user_id)
        balance = user.get("referral_balance", 0)
        details = (message.text or "").strip()
        if balance < Decimal(get_setting("minimum_withdrawal") or 100):
            await message.answer("❌ Ваш баланс менее 100 руб. Вывод недоступен.")
            await state.clear()
            return

        balance = request_withdrawal(user_id, details)
        admin_id = int((get_setting("admin_telegram_id") or "0").split(",")[0])
        text = (
            f"💸 <b>Заявка на вывод реферальных средств</b>\n"
            f"👤 Пользователь: @{html.quote(user.get('username') or 'N/A')} (ID: <code>{user_id}</code>)\n"
            f"💰 Сумма: <b>{balance:.2f} RUB</b>\n"
            f"📄 Реквизиты: <code>{html.quote(details)}</code>\n\n"
            f"/approve_withdraw_{user_id} /decline_withdraw_{user_id}"
        )
        await message.answer("Ваша заявка отправлена администратору. Ожидайте ответа.")
        await message.bot.send_message(admin_id, text, parse_mode="HTML")
        await state.clear()

    @user_router.message(F.text.regexp(r"^/approve_withdraw_\d+$"))
    async def approve_withdraw_handler(message: types.Message):
        if not is_admin(message.from_user.id):
            return
        try:
            user_id = int(message.text.split("_")[-1])
            balance = resolve_withdrawal(user_id, True)
            await message.answer(
                f"✅ Выплата {balance:.2f} RUB пользователю {user_id} подтверждена."
            )
            await message.bot.send_message(
                user_id,
                f"✅ Ваша заявка на вывод {balance:.2f} RUB одобрена. Деньги будут переведены в ближайшее время.",
            )
        except Exception:
            await message.answer("Не удалось выполнить операцию. Попробуйте позже.")

    @user_router.message(F.text.regexp(r"^/decline_withdraw_\d+$"))
    async def decline_withdraw_handler(message: types.Message):
        if not is_admin(message.from_user.id):
            return
        try:
            user_id = int(message.text.split("_")[-1])
            resolve_withdrawal(user_id, False)
            await message.answer(f"❌ Заявка пользователя {user_id} отклонена.")
            await message.bot.send_message(
                user_id,
                "❌ Ваша заявка на вывод отклонена. Проверьте корректность реквизитов и попробуйте снова.",
            )
        except Exception:
            await message.answer("Не удалось выполнить операцию. Попробуйте позже.")

    return user_router
