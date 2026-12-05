"""Telegram Stars invoices for digital subscriptions, settled in XTR.

`create_invoice` is the old bot's sending of the invoice. Payments opened through the core ports
never use it: the core sends the invoice from the update (plan 3.2, row 2.3). Calls take the bot
token and rate as `config` (`TelegramStarsConfig`); without it they come from the global settings.
"""

from decimal import ROUND_CEILING, Decimal

from aiogram import Bot
from aiogram.types import LabeledPrice

from shop_bot.integrations.payments.common import Invoice, PaymentError, PaymentEvent
from shop_bot.integrations.payments.config import TelegramStarsConfig, load

LABEL = "Telegram Stars"
Config = TelegramStarsConfig
MAX_STARS_PER_INVOICE = 100_000


def amount_for_rub(amount, rate):
    try:
        rubles = Decimal(str(amount))
        stars = (rubles / Decimal(rate)).to_integral_value(rounding=ROUND_CEILING)
        if not rubles.is_finite() or rubles <= 0 or stars < 1 or stars > MAX_STARS_PER_INVOICE:
            raise ValueError
        return int(stars)
    except (ValueError, TypeError, ArithmeticError):
        raise PaymentError("Telegram Stars amount is outside the supported range") from None


def settlement_amount(amount, currency, config=None):
    if currency != "RUB":
        raise PaymentError("Telegram Stars checkouts require RUB orders")
    config = config or load(Config)
    return amount_for_rub(amount, config.telegram_stars_rub_per_star), "XTR"


async def create_invoice(order, config=None):
    config = config or load(Config)
    if order["currency"] != "RUB":
        raise PaymentError("Telegram Stars checkouts require RUB orders")
    stars = order.get("provider_amount") or amount_for_rub(
        Decimal(order["amount_minor"]) / 100, config.telegram_stars_rub_per_star
    )
    if not 1 <= int(stars) <= MAX_STARS_PER_INVOICE:
        raise PaymentError("Telegram Stars amount is outside the supported range")
    try:
        chat_id = int(order["telegram_id"])
    except (KeyError, TypeError, ValueError):
        raise PaymentError("Telegram Stars checkout has no customer chat") from None
    bot = Bot(token=config.telegram_bot_token.get_secret_value())
    try:
        message = await bot.send_invoice(
            chat_id=chat_id,
            title="Подписка VLESS",
            description="Оплата заказа " + order["id"][:24],
            payload=order["id"],
            currency="XTR",
            prices=[LabeledPrice(label="Подписка", amount=int(stars))],
            provider_token="",
        )
    finally:
        await bot.session.close()
    return Invoice(f"stars-invoice-{chat_id}-{message.message_id}", None)


def normalize_transaction(transaction):
    source = getattr(transaction, "source", None)
    if (
        source is None
        or getattr(source, "transaction_type", None) != "invoice_payment"
        or not getattr(source, "invoice_payload", None)
    ):
        return None
    user = getattr(source, "user", None)
    if user is None:
        return None
    try:
        amount = int(transaction.amount)
        if isinstance(transaction.amount, bool) or amount <= 0:
            return None
        return PaymentEvent(
            external_id=str(transaction.id),
            order_id=str(source.invoice_payload),
            amount_minor=amount,
            currency="XTR",
            status="paid",
            telegram_user_id=str(user.id),
        )
    except (AttributeError, TypeError, ValueError):
        return None


def normalize_successful_payment(payment, telegram_user_id):
    if payment.currency != "XTR":
        raise PaymentError("Unexpected Telegram Stars currency")
    try:
        amount = int(payment.total_amount)
        if isinstance(payment.total_amount, bool) or amount < 1:
            raise ValueError
        return PaymentEvent(
            external_id=payment.telegram_payment_charge_id,
            order_id=payment.invoice_payload,
            amount_minor=amount,
            currency="XTR",
            status="paid",
            telegram_user_id=str(telegram_user_id),
        )
    except (AttributeError, TypeError, ValueError):
        raise PaymentError("Malformed Telegram Stars payment") from None


async def get_payment(order, config=None):
    config = config or load(Config)
    bot = Bot(token=config.telegram_bot_token.get_secret_value())
    try:
        transactions = await bot.get_star_transactions(limit=100)
    finally:
        await bot.session.close()
    for transaction in transactions.transactions:
        event = normalize_transaction(transaction)
        if event and event.order_id == order["id"]:
            if str(order["telegram_id"]) != event.telegram_user_id:
                raise PaymentError("Telegram Stars payer does not match the order")
            return event, None
    return None, None
