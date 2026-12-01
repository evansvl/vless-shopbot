"""Harness hooks of payments and the merchant gateway (row 2.3).

`shop.providers` is the fake provider HTTP side (`fakes.ProviderServer`); set its `respond` in
`seed`. Signed webhooks come from `fakes.signed_payment`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import pending

if TYPE_CHECKING:
    from ..harness import Shop

AREA, ROW = "payments", "2.3"


async def seed(shop: Shop) -> None:
    """Merchant methods and provider keys of the standard shop; stars on."""


async def provider_paid(shop: Shop, payment_id: str) -> None:
    """The merchant provider now reports this payment as paid."""
    raise pending(AREA, ROW, "provider_paid")


async def provider_event(shop: Shop, payment_id: str, kind: str, ref: str, amount_kop: int) -> None:
    """A refund, dispute or won dispute (`kind`) reported by the provider, as its webhook would."""
    raise pending(AREA, ROW, "provider_event")


async def set_payer(shop: Shop, payment_id: str, tg_user_id: int) -> None:
    """Another Telegram account is the payer of this payment."""
    raise pending(AREA, ROW, "set_payer")


async def cancel_payment(shop: Shop, payment_id: str) -> None:
    """The system cancels a pending payment."""
    raise pending(AREA, ROW, "cancel_payment")
