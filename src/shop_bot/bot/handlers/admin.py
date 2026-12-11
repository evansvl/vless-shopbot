import logging
from uuid import uuid4

from aiogram import Bot, F, Router, types
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext

from shop_bot.bot import keyboards
from shop_bot.bot.appearance import InlineKeyboardBuilder
from shop_bot.bot.common import (
    is_admin,
    is_url_reachable,
    registration_required,
)
from shop_bot.bot.states import Broadcast
from shop_bot.bot.storage import transition
from shop_bot.core.asyncio import run_sync
from shop_bot.services import broadcasts

logger = logging.getLogger(__name__)


def get_router():
    user_router = Router()
    user_router.message.filter(lambda event: is_admin(event.from_user.id))
    user_router.callback_query.filter(lambda event: is_admin(event.from_user.id))

    @user_router.callback_query(F.data == "start_broadcast")
    @registration_required
    async def start_broadcast_handler(callback: types.CallbackQuery, state: FSMContext):
        if not is_admin(callback.from_user.id):
            await callback.answer("У вас нет прав.", show_alert=True)
            return

        await callback.answer()
        await callback.message.edit_text(
            "Пришлите сообщение, которое вы хотите разослать всем пользователям.\n"
            "Вы можете использовать форматирование (<b>жирный</b>, <i>курсив</i>).\n"
            "Также поддерживаются фото, видео и документы.\n",
            reply_markup=keyboards.create_broadcast_cancel_keyboard(),
        )
        await transition(state, Broadcast.waiting_for_message, {"campaign_id": str(uuid4())})

    @user_router.message(Broadcast.waiting_for_message)
    async def broadcast_message_received_handler(message: types.Message, state: FSMContext):
        await state.update_data(message_to_send=message.model_dump_json())

        await message.answer(
            "Сообщение получено. Хотите добавить к нему кнопку со ссылкой?",
            reply_markup=keyboards.create_broadcast_options_keyboard(),
        )
        await state.set_state(Broadcast.waiting_for_button_option)

    @user_router.callback_query(
        Broadcast.waiting_for_button_option, F.data == "broadcast_add_button"
    )
    async def add_button_prompt_handler(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        await callback.message.edit_text(
            "Хорошо. Теперь отправьте мне текст для кнопки.",
            reply_markup=keyboards.create_broadcast_cancel_keyboard(),
        )
        await state.set_state(Broadcast.waiting_for_button_text)

    @user_router.message(Broadcast.waiting_for_button_text)
    async def button_text_received_handler(message: types.Message, state: FSMContext):
        await state.update_data(button_text=message.text)
        await message.answer(
            "Текст кнопки получен. Теперь отправьте ссылку (URL), куда она будет вести.",
            reply_markup=keyboards.create_broadcast_cancel_keyboard(),
        )
        await state.set_state(Broadcast.waiting_for_button_url)

    @user_router.message(Broadcast.waiting_for_button_url)
    async def button_url_received_handler(message: types.Message, state: FSMContext, bot: Bot):
        url_to_check = message.text

        is_valid = await is_url_reachable(url_to_check)

        if not is_valid:
            await message.answer(
                "❌ **Ссылка не прошла проверку.**\n\n"
                "Пожалуйста, убедитесь, что:\n"
                "1. Ссылка начинается с `http://` или `https://`.\n"
                "2. Доменное имя корректно (например, `example.com`).\n"
                "3. Сайт доступен в данный момент.\n\n"
                "Попробуйте еще раз."
            )
            return

        await state.update_data(button_url=url_to_check)
        await show_broadcast_preview(message, state, bot)

    @user_router.callback_query(
        Broadcast.waiting_for_button_option, F.data == "broadcast_skip_button"
    )
    async def skip_button_handler(callback: types.CallbackQuery, state: FSMContext, bot: Bot):
        await callback.answer()
        await state.update_data(button_text=None, button_url=None)
        await show_broadcast_preview(callback.message, state, bot)

    async def show_broadcast_preview(message: types.Message, state: FSMContext, bot: Bot):
        data = await state.get_data()
        message_json = data.get("message_to_send")
        original_message = types.Message.model_validate_json(message_json)

        button_text = data.get("button_text")
        button_url = data.get("button_url")

        preview_keyboard = None
        if button_text and button_url:
            builder = InlineKeyboardBuilder()
            builder.button(text=button_text, url=button_url)
            preview_keyboard = builder.as_markup()

        await message.answer(
            "Вот так будет выглядеть ваше сообщение. Отправляем?",
            reply_markup=keyboards.create_broadcast_confirmation_keyboard(),
        )

        await bot.copy_message(
            chat_id=message.chat.id,
            from_chat_id=original_message.chat.id,
            message_id=original_message.message_id,
            reply_markup=preview_keyboard,
        )

        await state.set_state(Broadcast.waiting_for_confirmation)

    @user_router.callback_query(Broadcast.waiting_for_confirmation, F.data == "confirm_broadcast")
    async def confirm_broadcast_handler(callback: types.CallbackQuery, state: FSMContext, bot: Bot):
        await callback.answer()
        data = await state.get_data()
        original_message = types.Message.model_validate_json(data["message_to_send"])
        await run_sync(
            broadcasts.queue,
            data["campaign_id"],
            {
                "source_chat_id": original_message.chat.id,
                "source_message_id": original_message.message_id,
                "button_text": data.get("button_text"),
                "button_url": data.get("button_url"),
            },
        )
        await state.clear()
        from shop_bot.bot import admin_keyboards

        await callback.message.edit_text(
            "✅ Рассылка поставлена в очередь. Результаты доступны в разделе «Рассылки».",
            reply_markup=admin_keyboards.keyboard([[("Рассылки", "admin:broadcasts")]]),
        )

    @user_router.callback_query(StateFilter(Broadcast), F.data == "cancel_broadcast")
    async def cancel_broadcast_handler(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer("Рассылка отменена.")
        await state.clear()
        from shop_bot.bot import admin_keyboards

        await callback.message.edit_text(
            "🛠 <b>Админ-панель</b>\n\nVLESS Shop Bot · управление",
            reply_markup=admin_keyboards.home(),
        )

    return user_router
