from decimal import Decimal

from aiogram.types import (
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from shop_bot.bot.appearance import InlineKeyboardBuilder
from shop_bot.core.time import parse_date, utcnow
from shop_bot.db.settings import get_setting
from shop_bot.integrations.payments import CHECKOUT_PROVIDERS

main_reply_keyboard = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="🏠 Главное меню")]], resize_keyboard=True
)


def create_main_menu_keyboard(
    user_keys: list, trial_available: bool, is_admin: bool
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="Каталог", callback_data="buy_new_key")

    if trial_available and get_setting("trial_enabled") == "true":
        builder.button(text="🎁 Попробовать бесплатно", callback_data="get_trial")

    builder.button(text="👤 Мой профиль", callback_data="show_profile")
    builder.button(text=f"🔑 Мои ключи ({len(user_keys)})", callback_data="manage_keys")
    if get_setting("enable_referrals") == "true":
        builder.button(text="🤝 Реферальная программа", callback_data="show_referral_program")
    builder.button(text="🆘 Поддержка", callback_data="show_help")
    builder.button(text="ℹ️ О проекте", callback_data="show_about")
    builder.button(text="❓ Как использовать", callback_data="howto_vless")
    if is_admin:
        builder.button(text="🛠 Админ-панель", callback_data="admin:home")

    layout = [
        1,
        1 if trial_available and get_setting("trial_enabled") == "true" else 0,
        2,
        1 if get_setting("enable_referrals") == "true" else 0,
        2,
        1,
        1 if is_admin else 0,
    ]
    actual_layout = [size for size in layout if size > 0]
    builder.adjust(*actual_layout)

    return builder.as_markup()


def create_broadcast_options_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ Добавить кнопку", callback_data="broadcast_add_button")
    builder.button(text="➡️ Пропустить", callback_data="broadcast_skip_button")
    builder.button(text="❌ Отмена", callback_data="cancel_broadcast")
    builder.adjust(2, 1)
    return builder.as_markup()


def create_broadcast_confirmation_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ Отправить всем", callback_data="confirm_broadcast")
    builder.button(text="❌ Отмена", callback_data="cancel_broadcast")
    builder.adjust(2)
    return builder.as_markup()


def create_broadcast_cancel_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="❌ Отмена", callback_data="cancel_broadcast")
    return builder.as_markup()


def create_about_keyboard(
    channel_url: str | None, terms_url: str | None, privacy_url: str | None
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if channel_url:
        builder.button(text="📰 Наш канал", url=channel_url)
    if terms_url:
        builder.button(text="📄 Условия использования", url=terms_url)
    if privacy_url:
        builder.button(text="🔒 Политика конфиденциальности", url=privacy_url)
    builder.button(text="⬅️ Назад в меню", callback_data="back_to_main_menu")
    builder.adjust(1)
    return builder.as_markup()


def create_support_keyboard(support_user: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if support_user:
        builder.button(text="🆘 Написать в поддержку", url=support_user)
    builder.button(text="⬅️ Назад в меню", callback_data="back_to_main_menu")
    builder.adjust(1)
    return builder.as_markup()


def create_plans_keyboard(plans: list[dict], action: str, key_id: int = 0) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for plan in plans:
        callback_data = f"buy_{plan['plan_id']}_{action}_{key_id}"
        price = Decimal(str(plan["price"]))
        displayed_price = format(price, ".0f" if price == price.to_integral_value() else ".2f")
        builder.button(
            text=f"{plan['plan_name']} - {displayed_price} RUB", callback_data=callback_data
        )
    back_callback = "manage_keys" if action == "extend" else "buy_new_key"
    builder.button(text="⬅️ Назад", callback_data=back_callback)
    builder.adjust(1)
    return builder.as_markup()


def create_skip_email_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="➡️ Продолжить без почты", callback_data="skip_email")
    builder.button(text="⬅️ Назад к тарифам", callback_data="back_to_plans")
    builder.adjust(1)
    return builder.as_markup()


def create_payment_method_keyboard(
    payment_methods: dict, action: str, key_id: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    for provider, module in CHECKOUT_PROVIDERS.items():
        if payment_methods and payment_methods.get(provider):
            builder.button(text=module.LABEL, callback_data="pay_" + provider)
    builder.button(text="⬅️ Назад", callback_data="back_to_email_prompt")
    builder.adjust(1)
    return builder.as_markup()


def create_payment_keyboard(payment_url: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="Перейти к оплате", url=payment_url)
    return builder.as_markup()


def create_keys_management_keyboard(keys: list) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if keys:
        for i, key in enumerate(keys):
            expiry_date = parse_date(key["expiry_date"])
            status_icon = "✅" if expiry_date > utcnow() and key.get("status") == "ACTIVE" else "❌"
            service_name = key.get("service_name", "VPN")
            button_text = f"{status_icon} Ключ #{i + 1} ({service_name}) (до {expiry_date.strftime('%d.%m.%Y')})"
            builder.button(text=button_text, callback_data=f"show_key_{key['key_id']}")
    builder.button(text="➕ Купить новый ключ", callback_data="buy_new_key")
    builder.button(text="⬅️ Назад в меню", callback_data="back_to_main_menu")
    builder.adjust(1)
    return builder.as_markup()


def create_key_info_keyboard(key_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ Продлить этот ключ", callback_data=f"extend_key_{key_id}")
    builder.button(text="📱 Показать QR-код", callback_data=f"show_qr_{key_id}")
    builder.button(text="📖 Инструкция", callback_data=f"howto_vless_{key_id}")
    builder.button(text="⬅️ Назад к списку ключей", callback_data="manage_keys")
    builder.adjust(1)
    return builder.as_markup()


def create_howto_vless_keyboard(
    android_url: str, linux_url: str, ios_url: str, windows_url: str
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="📱 Android", url=android_url)
    builder.button(text="📱 iOS", url=ios_url)
    builder.button(text="💻 Windows", url=windows_url)
    builder.button(text="🐧 Linux", url=linux_url)
    builder.button(text="⬅️ Назад в меню", callback_data="back_to_main_menu")
    builder.adjust(2, 2, 1)
    return builder.as_markup()


def create_howto_vless_keyboard_key(
    android_url: str, linux_url: str, ios_url: str, windows_url: str, key_id: int
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="📱 Android", url=android_url)
    builder.button(text="📱 iOS", url=ios_url)
    builder.button(text="💻 Windows", url=windows_url)
    builder.button(text="🐧 Linux", url=linux_url)
    builder.button(text="⬅️ Назад к ключу", callback_data=f"show_key_{key_id}")
    builder.adjust(2, 2, 1)
    return builder.as_markup()


def create_back_to_menu_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.button(text="⬅️ Назад в меню", callback_data="back_to_main_menu")
    return builder.as_markup()


def create_welcome_keyboard(
    channel_url: str | None,
    is_subscription_forced: bool = False,
    terms_url: str | None = None,
    privacy_url: str | None = None,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    if channel_url and terms_url and privacy_url and is_subscription_forced:
        builder.button(text="📢 Перейти в канал", url=channel_url)
        builder.button(text="📄 Условия использования", url=terms_url)
        builder.button(text="🔒 Политика конфиденциальности", url=privacy_url)
        builder.button(text="✅ Я подписался", callback_data="check_subscription_and_agree")
    elif channel_url and terms_url and privacy_url:
        builder.button(text="📢 Наш канал (не обязательно)", url=channel_url)
        builder.button(text="📄 Условия использования", url=terms_url)
        builder.button(text="🔒 Политика конфиденциальности", url=privacy_url)
        builder.button(text="✅ Принимаю условия", callback_data="check_subscription_and_agree")
    elif terms_url and privacy_url:
        builder.button(text="📄 Условия использования", url=terms_url)
        builder.button(text="🔒 Политика конфиденциальности", url=privacy_url)
        builder.button(text="✅ Принимаю условия", callback_data="check_subscription_and_agree")
    elif terms_url:
        builder.button(text="📄 Условия использования", url=terms_url)
        builder.button(text="✅ Принимаю условия", callback_data="check_subscription_and_agree")
    elif privacy_url:
        builder.button(text="🔒 Политика конфиденциальности", url=privacy_url)
        builder.button(text="✅ Принимаю условия", callback_data="check_subscription_and_agree")
    else:
        if channel_url:
            builder.button(
                text="📢 Перейти в канал"
                if is_subscription_forced
                else "📢 Наш канал (не обязательно)",
                url=channel_url,
            )
        builder.button(text="✅ Я подписался", callback_data="check_subscription_and_agree")
    builder.adjust(1)
    return builder.as_markup()
