import logging

from aiogram import Bot, F, Router, html, types
from aiogram.enums import ChatMemberStatus
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext

from shop_bot.bot import keyboards
from shop_bot.bot.common import process_successful_onboarding, registration_required, show_main_menu
from shop_bot.bot.states import Onboarding
from shop_bot.bot.storage import transition
from shop_bot.db.repositories import (
    get_user,
    register_user_if_not_exists,
    set_terms_agreed,
)
from shop_bot.db.settings import get_setting

logger = logging.getLogger(__name__)


def get_router():
    user_router = Router()

    @user_router.message(CommandStart())
    async def start_handler(
        message: types.Message, state: FSMContext, bot: Bot, command: CommandObject
    ):
        await transition(state, None, {})
        user_id = message.from_user.id
        username = message.from_user.username or message.from_user.full_name
        referrer_id = None

        if command.args and command.args.startswith("ref_"):
            try:
                potential_referrer_id = int(command.args.split("_")[1])
                if potential_referrer_id != user_id:
                    referrer_id = potential_referrer_id
                    logger.info(f"New user {user_id} was referred by {referrer_id}")
            except (IndexError, ValueError):
                logger.warning(f"Invalid referral code received: {command.args}")

        register_user_if_not_exists(user_id, username, referrer_id)
        user_id = message.from_user.id
        username = message.from_user.username or message.from_user.full_name
        user_data = get_user(user_id)

        if user_data and user_data.get("agreed_to_terms"):
            await message.answer(
                f"👋 Снова здравствуйте, {html.bold(html.quote(message.from_user.full_name))}!",
                reply_markup=keyboards.main_reply_keyboard,
            )
            await show_main_menu(message)
            return

        terms_url = get_setting("terms_url")
        privacy_url = get_setting("privacy_url")
        channel_url = get_setting("channel_url")

        is_subscription_forced = get_setting("force_subscription") == "true"
        show_welcome_screen = bool(
            (is_subscription_forced and channel_url) or terms_url or privacy_url
        )

        if not show_welcome_screen:
            set_terms_agreed(user_id)
            await show_main_menu(message)
            return

        custom_legal_message = get_setting("bot_legal_message")
        welcome_parts = (
            [html.quote(custom_legal_message)]
            if custom_legal_message
            else ["<b>Добро пожаловать!</b>\n"]
        )

        if not custom_legal_message and is_subscription_forced and channel_url:
            welcome_parts.append(
                "Для доступа ко всем функциям, пожалуйста, подпишитесь на наш канал.\n"
            )

        if not custom_legal_message and terms_url and privacy_url:
            welcome_parts.append(
                "Также необходимо ознакомиться с нашими Условиями использования и Политикой конфиденциальности."
            )
        elif not custom_legal_message and terms_url:
            welcome_parts.append(
                "Также необходимо ознакомиться и принять наши Условия использования."
            )
        elif not custom_legal_message and privacy_url:
            welcome_parts.append(
                "Также необходимо ознакомиться с нашей Политикой конфиденциальности."
            )

        if not custom_legal_message:
            welcome_parts.append("\nПосле этого нажмите кнопку ниже.")
        final_text = "\n".join(welcome_parts)

        await message.answer(
            final_text,
            reply_markup=keyboards.create_welcome_keyboard(
                channel_url=channel_url,
                is_subscription_forced=is_subscription_forced,
                terms_url=terms_url,
                privacy_url=privacy_url,
            ),
            disable_web_page_preview=True,
        )
        await state.set_state(Onboarding.waiting_for_subscription_and_agreement)

    @user_router.callback_query(F.data == "check_subscription_and_agree")
    async def check_subscription_handler(
        callback: types.CallbackQuery, state: FSMContext, bot: Bot
    ):
        user_id = callback.from_user.id
        channel_url = get_setting("channel_url")
        is_subscription_forced = get_setting("force_subscription") == "true"

        if not is_subscription_forced or not channel_url:
            await process_successful_onboarding(callback, state)
            return

        try:
            if "@" not in channel_url and "t.me/" not in channel_url:
                logger.error("operation=channel_check invalid_channel=true")
                await callback.answer(
                    "Не удалось проверить подписку. Обратитесь в поддержку.", show_alert=True
                )
                return

            channel_id = "@" + channel_url.split("/")[-1] if "t.me/" in channel_url else channel_url
            member = await bot.get_chat_member(chat_id=channel_id, user_id=user_id)

            if member.status in [
                ChatMemberStatus.MEMBER,
                ChatMemberStatus.ADMINISTRATOR,
                ChatMemberStatus.CREATOR,
            ]:
                await process_successful_onboarding(callback, state)
            else:
                await callback.answer(
                    "Вы еще не подписались на канал. Пожалуйста, подпишитесь и попробуйте снова.",
                    show_alert=True,
                )

        except Exception as e:
            logger.error(
                f"Ошибка при проверке подписки для user_id {user_id} на канал {channel_url}: {e}"
            )
            await callback.answer(
                "Не удалось проверить подписку. Убедитесь, что бот является администратором канала. Попробуйте позже.",
                show_alert=True,
            )

    @user_router.message(Onboarding.waiting_for_subscription_and_agreement)
    async def onboarding_fallback_handler(message: types.Message):
        await message.answer(
            "Пожалуйста, выполните требуемые действия и нажмите на кнопку в сообщении выше."
        )

    @user_router.message(F.text == "🏠 Главное меню")
    @registration_required
    async def main_menu_handler(message: types.Message, state: FSMContext):
        await state.clear()
        await show_main_menu(message)

    @user_router.callback_query(F.data == "back_to_main_menu")
    @registration_required
    async def back_to_main_menu_handler(callback: types.CallbackQuery, state: FSMContext):
        await state.clear()
        await callback.answer()
        await show_main_menu(callback.message, edit_message=True)

    return user_router
