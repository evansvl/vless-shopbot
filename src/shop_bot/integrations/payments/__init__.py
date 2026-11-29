"""Supported payment integrations."""

from shop_bot.integrations.payments import cryptobot, heleket, platega, telegram_stars

PROVIDERS = {
    "platega": platega,
    "cryptobot": cryptobot,
    "heleket": heleket,
    "telegram_stars": telegram_stars,
}
CHECKOUT_PROVIDERS = {
    "platega": platega,
    "cryptobot": cryptobot,
    "telegram_stars": telegram_stars,
}
WEBHOOK_PROVIDERS = {"platega": platega, "cryptobot": cryptobot, "heleket": heleket}
