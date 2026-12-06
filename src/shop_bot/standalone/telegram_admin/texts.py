"""Words and emoji of the Telegram admin (row 3.7, design 11), from the shipap bot.

The admin is standalone-only: its texts are not in the core catalog, not overridable and not in
the settings form. They are the words of `sunrise_bot/admin_flow.py` and `sunrise_bot/copy.py`;
the emoji are `sunrise_bot/theme.py` (`ICONS` and `ADMIN_ICON_ALIASES`), resolved to the
characters. Long dashes of the old texts are replaced (owner, 30.11.2026).
"""

from __future__ import annotations

from types import MappingProxyType

ICONS = MappingProxyType(
    {
        "admin": "⚙️",
        "admin_heading": "🛠",
        "main": "🏠",
        "back": "⬅️",
        "stats": "💳",
        "stats_heading": "📊",
        "today": "🗓",
        "all": "📊",
        "period": "📆",
        "period_heading": "🗓",
        "referrals": "👥",
        "referrals_heading": "🤲",
        "referral_reward": "🏆",
        "referral_count": "👫",
        "products": "🛍",
        "products_heading": "🛒",
        "settings": "📱",
        "settings_heading": "💻",
        "messages": "💬",
        "users": "👤",
        "users_heading": "🪪",
        "profile": "👤",
        "subscription": "🎫",
        "next": "⬆️",
        "prev": "⬇️",
        "save": "✅",
        "error_heading": "⚠️",
        "confirm_heading": "❔",
        "success_heading": "☑️",
        "stale_heading": "🔃",
        "devices_heading": "💻",
        "warn": "⚠️",
        "block": "🚫",
        "unblock": "🔓",
        "remove_warning": "✅",
        "message": "💬",
        "gift": "🎁",
        "invitees": "👥",
        "open": "🔗",
        "clear": "🔓",
        "apply": "✔️",
        "year": "🕒",
        "subscriptions": "🗂",
        "history": "💳",
        "bonuses": "🎁",
        "devices": "📱",
        "recurring": "⏳",
        "order": "🔎",
        "cancel": "⛔️",
        "cash": "👛",
        "link": "🔗",
        "admin_promos": "🎫",
        "admin_promo_create": "➕",
        "admin_promo_percent": "📉",
        "admin_promo_fixed_rub": "💴",
        "admin_promo_free_days": "🎁",
        "admin_promo_all": "🌍",
        "admin_promo_first_purchase": "🐣",
        "admin_promo_renewal": "🔄",
        "admin_promo_confirm": "✅",
    }
)

ADMIN_TITLE = "Админ-панель"
UNAVAILABLE_TITLE = "Действие недоступно"
UNAVAILABLE = "Это действие доступно только владельцу."
NOT_FOUND_TITLE = "Страница не найдена"
NOT_FOUND = "Раздел недоступен. Вернитесь к списку разделов."
STALE_TITLE = "Меню обновлено"
STALE = "Кнопка устарела. Используйте актуальные кнопки."
CHECK_TITLE = "Проверьте данные"
BACK = "Назад"
MAIN = "Главное меню"
NEXT = "Следующая"
PREVIOUS = "Предыдущая"
AUDIT_REASON = "Подтверждённое действие через Telegram"
UNKNOWN_MONEY = "неизвестно"
ROLES = MappingProxyType({"owner": "владелец", "admin": "администратор"})


def brand_line(brand: str) -> str:
    """The subtitle of the admin menu: «Example VPN · управление» (`copy.admin_brand`)."""
    return f"{brand} · управление" if brand else "Управление магазином"
