"""Button decoration observed in Sunrise Shop on 2026-10-21; callbacks stay intact."""

import logging
import re

from aiogram.exceptions import TelegramBadRequest
from aiogram.utils.keyboard import InlineKeyboardBuilder as BaseBuilder

from shop_bot.db.settings import get_setting

log = logging.getLogger(__name__)
ICONS = dict(
    catalog="5983399041197675256",
    subscriptions="5875462364110787088",
    profile="5771887475421090729",
    bonus="6032937473162614352",
    stats="5967548335542767952",
    help="5886666250158870040",
    admin="5877260593903177342",
    referrals="5915556996215476302",
    back="5875082500023258804",
    home="5967822972931542886",
    next="6005807101056651268",
)


def decoration(text, callback):
    label = re.sub(r"^[^\w]+", "", text).strip()
    if label == "Главное меню":
        return "home", "danger"
    if label.startswith(("Назад", "Отмена", "Предыдущ")) or callback.startswith("back_"):
        return "back", "danger"
    if callback == "back_to_main_menu":
        return "home", "danger"
    if label.startswith(("Отключить", "Удалить", "Отозвать")):
        return "subscriptions", "danger"
    if label.startswith(("Сохранить", "Подтвердить", "Отправить всем")):
        return "catalog", "success"
    if callback == "admin:home":
        return "admin", "primary"
    if callback.startswith(("admin:tariffs:", "admin:tariff:new")) or callback == "buy_new_key":
        return "catalog", "primary"
    if callback.startswith("admin:referrals:") or callback == "show_referral_program":
        return "referrals", None
    if callback in ("manage_keys",) or callback.startswith(("show_key_", "extend_key_")):
        return "subscriptions", None
    if callback in ("show_profile", "admin:users") or callback.startswith("admin:person:"):
        return "profile", None
    if callback == "admin:stats":
        return "stats", None
    if callback in ("admin:broadcasts", "start_broadcast", "show_help", "howto_vless"):
        return "help", None
    if callback == "get_trial":
        return "bonus", None
    if label in ("Далее", "Следующая"):
        return "next", None
    return None, None


class InlineKeyboardBuilder(BaseBuilder):
    def button(self, *, text, **kwargs):
        icon, style = decoration(text, kwargs.get("callback_data", ""))
        if icon:
            kwargs["icon_custom_emoji_id"] = ICONS[icon]
            text = re.sub(r"^[^\w]+", "", text).strip()
        if style:
            kwargs["style"] = style
        return super().button(text=text, **kwargs)


class EmojiFallback:
    """Retry only an explicitly rejected cosmetic request, never an ambiguous send."""

    def __init__(self):
        self.enabled = get_setting("telegram_custom_emoji") != "false"

    @staticmethod
    def without_icons(method):
        markup = method.reply_markup.model_copy(deep=True)
        for row in markup.inline_keyboard:
            for button in row:
                button.icon_custom_emoji_id = None
        return method.model_copy(update={"reply_markup": markup})

    async def __call__(self, make_request, bot, method):
        markup = getattr(method, "reply_markup", None)
        has_icons = any(
            b.icon_custom_emoji_id for row in getattr(markup, "inline_keyboard", []) for b in row
        )
        if has_icons and not self.enabled:
            return await make_request(bot, self.without_icons(method))
        try:
            return await make_request(bot, method)
        except TelegramBadRequest as exc:
            message = exc.message.lower()
            if not has_icons or not any(
                s in message for s in ("custom emoji", "custom_emoji", "premium")
            ):
                raise
            self.enabled = False
            log.warning(
                "operation=telegram_presentation custom_emoji_rejected=true fallback=plain_buttons"
            )
            return await make_request(bot, self.without_icons(method))
