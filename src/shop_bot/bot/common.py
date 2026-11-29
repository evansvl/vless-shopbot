import re
from functools import wraps
from urllib.parse import urlsplit

from aiogram import html, types
from aiogram.exceptions import TelegramBadRequest

from shop_bot.bot import keyboards
from shop_bot.db.repositories import get_user, set_terms_agreed
from shop_bot.db.settings import get_setting
from shop_bot.db.subscriptions import get_user_keys


def is_admin(user_id):
    return str(user_id) in (get_setting("admin_telegram_id") or "").replace(" ", "").split(",")


def is_valid_email(email):
    return (
        isinstance(email, str)
        and len(email) <= 254
        and bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email))
    )


async def show_main_menu(message, edit_message=False):
    user = get_user(message.chat.id)
    markup = keyboards.create_main_menu_keyboard(
        get_user_keys(message.chat.id), not (user and user["trial_used"]), is_admin(message.chat.id)
    )
    welcome = get_setting("bot_welcome_message")
    text = "🏠 <b>Главное меню</b>\n\n" + (
        html.quote(welcome) if welcome else "Выберите действие:"
    )
    if edit_message:
        try:
            await message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest as exc:
            if "message is not modified" not in exc.message:
                raise
    else:
        await message.answer(text, reply_markup=markup)


def registration_required(handler):
    @wraps(handler)
    async def decorated(event, *args, **kwargs):
        user = get_user(event.from_user.id)
        if user and user["agreed_to_terms"] and not user["is_banned"]:
            return await handler(event, *args, **kwargs)
        text = "Пожалуйста, для начала работы со мной, отправьте команду /start"
        if isinstance(event, types.CallbackQuery):
            await event.answer(text, show_alert=True)
        else:
            await event.answer(text)

    return decorated


async def process_successful_onboarding(callback, state):
    await callback.answer("✅ Спасибо! Доступ предоставлен.")
    set_terms_agreed(callback.from_user.id)
    await state.clear()
    await callback.message.delete()
    await callback.message.answer(
        "Приятного использования!", reply_markup=keyboards.main_reply_keyboard
    )
    await show_main_menu(callback.message)


async def is_url_reachable(url):
    # Validate syntax only: fetching administrator-supplied URLs would allow SSRF.
    if not isinstance(url, str):
        return False
    parts = urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.hostname) and not parts.username
