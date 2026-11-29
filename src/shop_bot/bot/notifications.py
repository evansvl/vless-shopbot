import json
import logging
from decimal import Decimal
from html import escape

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from shop_bot.bot import keyboards
from shop_bot.bot.texts import get_purchase_success_text
from shop_bot.core.asyncio import run_sync
from shop_bot.core.exceptions import ServiceError
from shop_bot.core.time import parse_date, utcnow
from shop_bot.db import notifications as notification_repo
from shop_bot.db.subscriptions import get_key_by_id, get_user_keys
from shop_bot.services.subscriptions.runtime import operation_lock

log = logging.getLogger(__name__)


async def deliver_pending(bot):
    try:
        async with operation_lock(name="notifications"):
            await _deliver_pending(bot)
    except ServiceError:
        return


async def _deliver_pending(bot):
    rows = await run_sync(notification_repo.pending, bot.id)
    for row in rows:
        token = await run_sync(notification_repo.claim, row["id"], bot.id)
        if not token:
            continue
        try:
            payload = json.loads(row["payload"])
            if not isinstance(payload, dict):
                raise ValueError("Invalid notification payload")
            if payload.get("kind") == "broadcast":
                text, markup = None, None
                if payload.get("button_text") and payload.get("button_url"):
                    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

                    markup = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text=payload["button_text"], url=payload["button_url"]
                                )
                            ]
                        ]
                    )
            else:
                text, markup = _render(row)
        except (KeyError, TypeError, ValueError):
            await run_sync(
                notification_repo.finish, row["id"], token, "failed", error="InvalidPayload"
            )
            continue
        try:
            if payload.get("kind") == "broadcast" and payload.get("source_message_id"):
                message = await bot.copy_message(
                    chat_id=row["telegram_id"],
                    from_chat_id=payload["source_chat_id"],
                    message_id=payload["source_message_id"],
                    reply_markup=markup,
                )
            else:
                message = await bot.send_message(
                    row["telegram_id"],
                    payload["text"] if payload.get("kind") == "broadcast" else text,
                    reply_markup=markup,
                    **({"parse_mode": None} if payload.get("kind") == "broadcast" else {}),
                )
        except TelegramRetryAfter as exc:
            # Telegram explicitly rejected this request without sending it.
            await run_sync(
                notification_repo.finish,
                row["id"],
                token,
                "pending",
                error="RateLimited",
                delay=exc.retry_after,
            )
            continue
        except (TelegramBadRequest, TelegramForbiddenError) as exc:
            await run_sync(
                notification_repo.finish, row["id"], token, "failed", error=type(exc).__name__
            )
            continue
        except Exception as exc:
            log.warning(
                "operation=notification notification_id=%s telegram_id=%s error_type=%s",
                row["id"],
                row["telegram_id"],
                type(exc).__name__,
            )
            await run_sync(
                notification_repo.finish, row["id"], token, "uncertain", error=type(exc).__name__
            )
            continue
        await run_sync(
            notification_repo.finish,
            row["id"],
            token,
            "sent",
            message_id=getattr(message, "message_id", None),
        )


def _render(row, *, check_stale=True):
    data = json.loads(row["payload"])
    if not isinstance(data, dict):
        raise ValueError("Invalid notification payload")
    if data.get("kind") == "admin_purchase":
        action = "Продление" if data.get("action") == "extend" else "Подписка"
        provider = {
            "platega": "Platega",
            "cryptobot": "CryptoBot",
            "heleket": "Heleket",
            "telegram_stars": "Telegram Stars",
        }.get(
            data["provider"], data["provider"]
        )
        text = (
            f"📊 <b>Новая покупка!</b>\n\n"
            f"👤 Покупатель: @{escape(data['username'] or 'N/A')} (ID: <code>{data['user_id']}</code>)\n"
            f"🏪 Товар: {action}: {escape(data['plan_name'])}\n"
            f"💠 Метод: {escape(provider)}\n💵 Сумма: {Decimal(str(data['amount'])):.2f} RUB"
        )
    elif data.get("kind") in ("device_added", "device_deleted"):
        deleted = data["kind"] == "device_deleted"
        title = "🗑 Удаление устройства" if deleted else "📱 Новое устройство"
        text = (
            f"{title} (Remnawave)\n\n"
            f"👤 Пользователь: @{escape(data['username'] or 'N/A')} (ID: <code>{data['user_id']}</code>)\n"
            f"💻 HWID: <code>{escape(data['hwid'])}</code>"
        )
        if deleted:
            text += (
                f"\n\n📊 Статистика удалений:\n"
                f"└ Устройства (за месяц/всего): {data['month_count']} / {data['total_count']}\n"
                "\nУчитываются события с момента подключения уведомлений. "
                "Источник действия, массовые сбросы и предупреждения Remnawave не передаёт."
            )
        from shop_bot.bot.admin_keyboards import keyboard

        return text, keyboard(
            [[("Профиль пользователя", f"admin:person:{data['user_id']}")]], back="admin:home"
        )
    elif data.get("kind") == "referral_reward":
        text = (
            f"🎉 Ваш реферал @{escape(data['username'] or 'пользователь')} совершил покупку на сумму {Decimal(str(data['amount'])):.2f} RUB!\n"
            f"💰 На ваш баланс начислено вознаграждение: {data['reward']} RUB."
        )
    else:
        return _subscription_message(row, data, check_stale=check_stale)
    return text, None


def _subscription_message(row, data, *, check_stale=True):
    key = get_key_by_id(data["key_id"])
    if not key:
        raise ValueError("Missing subscription")
    if check_stale and data.get("kind") == "expiry":
        remaining = (parse_date(key["expiry_date"]) - utcnow()).total_seconds() / 3600
        if (
            data.get("expiry") != key["expiry_date"]
            or not data["hours"] - 1 < remaining <= data["hours"]
        ):
            raise ValueError("Stale expiry notification")
    keys = get_user_keys(row["telegram_id"])
    number = next((i + 1 for i, k in enumerate(keys) if k["key_id"] == key["key_id"]), 1)
    if data.get("kind") == "expiry":
        text = (
            f"⚠️ <b>Внимание!</b> ⚠️\n\nСрок действия вашей подписки истекает через <b>{data['hours']} ч.</b>\n"
            f"Дата окончания: <b>{parse_date(key['expiry_date']).strftime('%d.%m.%Y в %H:%M')}</b>\n\nПродлите подписку, чтобы не остаться без доступа к VPN!"
        )
    else:
        text = get_purchase_success_text(
            data["action"], number, parse_date(key["expiry_date"]), key["subscription_url"]
        )
    markup = keyboards.create_key_info_keyboard(key["key_id"])
    return text, markup
