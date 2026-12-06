import hashlib
import re
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import UUID

from werkzeug.security import generate_password_hash

from shop_bot.core.config import get_settings
from shop_bot.core.exceptions import ServiceError
from shop_bot.db.session import connect
from shop_bot.db.settings import (
    delete_setting,
    get_all_settings,
    get_setting,
    update_settings,
)
from vless_shopbot_core.settings.validators import ADMIN_IDS_MESSAGE, admin_id_items

SECRET_KEYS = {
    "telegram_bot_token",
    "support_bot_token",
    "remnawave_api_token",
    "remnawave_webhook_secret",
    "cryptobot_token",
    "heleket_api_key",
    "platega_secret",
}
BOOLEAN_KEYS = {
    "force_subscription",
    "trial_enabled",
    "enable_referrals",
    "telegram_custom_emoji",
    "maintenance_enabled",
}
TEXT_KEYS = {
    "service_name",
    "bot_welcome_message",
    "bot_legal_message",
    "bot_faq_intro",
    "faq_purchase",
    "faq_recurring",
    "faq_one_click",
    "faq_promos",
    "faq_referrals",
    "discount_cap",
    "bonus_cap",
    "terms_version",
    "privacy_version",
    "remnawave_node_uuids",
    "panel_login",
    "about_text",
    "terms_url",
    "privacy_url",
    "android_url",
    "ios_url",
    "windows_url",
    "linux_url",
    "support_user",
    "support_text",
    "channel_url",
    "telegram_bot_username",
    "admin_telegram_id",
    "heleket_merchant_id",
    "platega_merchant_id",
    "cryptobot_environment",
    "telegram_stars_rub_per_star",
    "domain",
    "referral_percentage",
    "referral_discount",
    "trial_duration_days",
    "minimum_withdrawal",
    "support_group_id",
    "remnawave_base_url",
    "remnawave_subscription_hosts",
}


def initialize_credentials():
    settings = get_settings()
    password_hash = get_setting("panel_password_hash")
    if not password_hash:
        old_password = get_setting("panel_password")
        password = settings.panel_password.get_secret_value() or old_password
        if not password or password == "admin" or len(password) < 12:
            raise ValueError(
                "Set PANEL_PASSWORD to a unique password of at least 12 characters for first run"
            )
        password_hash = generate_password_hash(password)
        values = {"panel_password_hash": password_hash}
        if settings.panel_password.get_secret_value():
            values["panel_login"] = settings.panel_login
        from shop_bot.port.context import current

        if runtime := current():
            with runtime.db.transaction():
                update_settings(values)
                delete_setting("panel_password")
        else:
            with connect(immediate=True) as conn:
                for key, value in values.items():
                    conn.execute(
                        "INSERT INTO bot_settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, value),
                    )
                conn.execute("DELETE FROM bot_settings WHERE key='panel_password'")
    else:
        # Reject malformed hashes clearly, rather than failing each login request.
        from werkzeug.security import check_password_hash

        try:
            if len(password_hash.split("$")) != 3 or not all(password_hash.split("$")):
                raise ValueError
            check_password_hash(password_hash, "startup-validation")
        except (ValueError, TypeError):
            raise ValueError(
                "Invalid panel_password_hash in database; restore credentials from backup"
            ) from None
        with connect() as conn:
            conn.execute("DELETE FROM bot_settings WHERE key='panel_password'")


def auth_stamp():
    return hashlib.sha256(
        ((get_setting("panel_password_hash") or "") + (get_setting("panel_login") or "")).encode()
    ).hexdigest()


def public_settings():
    data = get_all_settings()
    for key in SECRET_KEYS | {"panel_password", "panel_password_hash"}:
        data.pop(key, None)
    return {key: value for key, value in data.items() if key in TEXT_KEYS | BOOLEAN_KEYS}


def save_settings(form):
    values = {key: form.get(key, "").strip() for key in TEXT_KEYS if key in form}
    for key in SECRET_KEYS:
        if form.get(key, "").strip():
            values[key] = form[key].strip()
    for key in BOOLEAN_KEYS:
        if key in form:
            values[key] = "true" if form.getlist(key)[-1] == "true" else "false"
    if values.get("admin_telegram_id"):
        # The rule of the bot's start and of the settings schema (row 3.7): stored as numbers.
        admins, bad = admin_id_items(values["admin_telegram_id"])
        if bad:
            raise ServiceError(ADMIN_IDS_MESSAGE)
        values["admin_telegram_id"] = ",".join(str(admin) for admin in admins)
    try:
        if "remnawave_subscription_hosts" in values:
            hosts = [
                value.strip().lower()
                for value in values["remnawave_subscription_hosts"].split(",")
                if value.strip()
            ]
            if any(
                not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", host) or ".." in host or len(host) > 253
                for host in hosts
            ):
                raise ValueError
            values["remnawave_subscription_hosts"] = ",".join(hosts)
        if "remnawave_webhook_secret" in values and not re.fullmatch(
            r"[A-Za-z0-9]{32,256}", values["remnawave_webhook_secret"]
        ):
            raise ValueError
        for key in ("referral_percentage", "referral_discount", "discount_cap", "bonus_cap"):
            if key in values and not 0 <= Decimal(values[key]) <= 100:
                raise ValueError
        if "referral_discount" in values and Decimal(values["referral_discount"]) == 100:
            raise ValueError
        if "remnawave_node_uuids" in values:
            values["remnawave_node_uuids"] = ",".join(
                str(UUID(item.strip()))
                for item in values["remnawave_node_uuids"].split(",")
                if item.strip()
            )
        for key in ("terms_version", "privacy_version", "service_name"):
            if key in values and (
                len(values[key]) > 100 or any(ord(char) < 32 for char in values[key])
            ):
                raise ValueError
        for key in (
            "bot_welcome_message",
            "bot_legal_message",
            "bot_faq_intro",
            "faq_purchase",
            "faq_recurring",
            "faq_one_click",
            "faq_promos",
            "faq_referrals",
            "about_text",
            "support_text",
        ):
            if key in values and (
                len(values[key]) > 3000
                or any(ord(char) < 32 and char not in "\n\r\t" for char in values[key])
            ):
                raise ValueError
        for key in ("trial_duration_days", "minimum_withdrawal"):
            if key in values and not 0 < Decimal(values[key]) <= 36500:
                raise ValueError
        if "trial_duration_days" in values:
            int(values["trial_duration_days"])
        if values.get("support_group_id"):
            for number in values["support_group_id"].split(","):
                int(number.strip())
        for key in (
            "remnawave_base_url",
            "terms_url",
            "privacy_url",
            "android_url",
            "ios_url",
            "windows_url",
            "linux_url",
            "support_user",
            "channel_url",
        ):
            if values.get(key):
                parts = urlsplit(values[key])
                if parts.scheme not in ("https", "http") or not parts.netloc or parts.username:
                    raise ValueError
        for key in ("heleket_merchant_id", "platega_merchant_id"):
            if values.get(key):
                UUID(values[key])
        if "cryptobot_environment" in values and values["cryptobot_environment"] not in (
            "mainnet",
            "testnet",
        ):
            raise ValueError
        if "telegram_stars_rub_per_star" in values:
            stars_rate = Decimal(values["telegram_stars_rub_per_star"])
            if (
                not stars_rate.is_finite()
                or not Decimal("0.01") <= stars_rate <= Decimal("10000")
                or stars_rate.as_tuple().exponent < -6
            ):
                raise ValueError
        for key in SECRET_KEYS:
            if key in values and any(ord(c) < 32 or ord(c) > 126 for c in values[key]):
                raise ValueError
        if "panel_login" in values and not values["panel_login"]:
            raise ValueError
    except (ValueError, TypeError, ArithmeticError):
        raise ServiceError(
            "Проверьте URL, идентификаторы, числовые настройки и тексты сообщений."
        ) from None
    if form.get("panel_password"):
        if len(form["panel_password"]) < 12:
            raise ServiceError("Пароль должен содержать не менее 12 символов.")
        values["panel_password_hash"] = generate_password_hash(form["panel_password"])
    update_settings(values)
