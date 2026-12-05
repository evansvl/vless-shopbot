from decimal import Decimal

from shop_bot.core.exceptions import ServiceError
from shop_bot.db import referrals
from shop_bot.db.settings import get_setting


def request_withdrawal(telegram_id, details):
    if not details or len(details) > 1000:
        raise ServiceError("Пожалуйста, отправьте текстовые реквизиты для вывода.")
    try:
        minimum = Decimal(get_setting("minimum_withdrawal") or 100)
        if not minimum.is_finite() or minimum <= 0:
            raise ValueError
    except (ValueError, TypeError, ArithmeticError):
        raise ServiceError("Вывод временно недоступен. Обратитесь в поддержку.") from None
    return referrals.request_withdrawal(telegram_id, details, minimum)


def resolve_withdrawal(telegram_id, approve):
    return referrals.resolve_withdrawal(telegram_id, approve)
