"""Payment-link validation using the application's authoritative provider registry."""

from urllib.parse import urlparse

from shop_bot.integrations.payments import PROVIDERS


def checkout_url(value, allowed_hosts):
    if not isinstance(value, str) or len(value) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        return None
    try:
        url = urlparse(value)
        if (
            url.scheme == "https"
            and url.hostname in allowed_hosts
            and not url.username
            and not url.password
            and url.port in {None, 443}
            and not url.fragment
        ):
            return value
    except ValueError:
        pass
    return None


def provider_checkout_url(value, provider, allowed_hosts=()):
    if not isinstance(provider, str) or provider not in PROVIDERS:
        return None
    return checkout_url(value, allowed_hosts)
