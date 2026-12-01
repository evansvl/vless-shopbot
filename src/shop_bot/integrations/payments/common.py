import re
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import urlsplit

import httpx

from shop_bot.core.config import get_settings


class PaymentError(Exception):
    pass


class PaymentRejected(PaymentError):
    """The provider explicitly rejected the request; no invoice was accepted."""


class PaymentUnavailable(PaymentError):
    """Transport/server failure; a write's outcome can be ambiguous."""


@dataclass(frozen=True)
class Invoice:
    id: str
    url: str | None

    def __post_init__(self):
        if (
            not isinstance(self.id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", self.id)
            or self.url is not None
            and not isinstance(self.url, str)
        ):
            raise PaymentError("Malformed provider invoice")
        if self.url is None:
            return
        try:
            parts = urlsplit(self.url)
            if (
                parts.scheme != "https"
                or not parts.hostname
                or parts.username
                or parts.password
                or any(ord(c) < 32 for c in self.url)
            ):
                raise ValueError
        except ValueError:
            raise PaymentError("Malformed provider invoice") from None


@dataclass(frozen=True)
class PaymentEvent:
    external_id: str
    order_id: str | None
    amount_minor: int
    currency: str
    status: str
    telegram_user_id: str | None = None

    def __post_init__(self):
        if not isinstance(self.external_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,128}", self.external_id
        ):
            raise PaymentError("Malformed external payment identity")


def amount_string(amount_minor):
    return f"{Decimal(amount_minor) / 100:.2f}"


def minor(value) -> int:
    try:
        amount = Decimal(str(value)) * 100
        if (
            not amount.is_finite()
            or amount < 0
            or amount > 2**63 - 1
            or amount != amount.to_integral_value()
        ):
            raise ValueError
        return int(amount)
    except (ValueError, TypeError, ArithmeticError):
        raise PaymentError("Invalid payment amount") from None


async def request_json(method, url, *, transport=None, **kwargs):
    """JSON request to a provider; `transport` replaces the real network (tests, standalone)."""
    client_options = {"timeout": get_settings().payment_timeout}
    if transport is not None:
        client_options["transport"] = transport
    try:
        async with httpx.AsyncClient(**client_options) as client:
            response = await client.request(method, url, **kwargs)
            if response.status_code in (400, 401, 403, 422):
                raise PaymentRejected("Payment provider rejected request")
            response.raise_for_status()
            data = response.json(parse_float=Decimal)
            if not isinstance(data, dict):
                raise ValueError
            return data
    except httpx.HTTPError:
        # Never propagate URLs, credentials, or remote response bodies.
        raise PaymentUnavailable("Payment provider unavailable") from None
    except ValueError:
        raise PaymentError("Malformed provider response") from None
