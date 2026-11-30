"""The standard example shop used by the fakes and described by `contracts.Harness`.

All data is made up: brand «Example VPN», bot @example_vpn_bot, addresses on *.example.
"""

from __future__ import annotations

from datetime import UTC, datetime

from ..models import DeviceTerms, LegalDocument, LegalSet, TariffGroup, TariffOption
from ..settings import ShopSettings

T0 = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
BRAND = "Example VPN"
BOT_USERNAME = "example_vpn_bot"
LEGAL_URL = "https://vpn.example/legal"
SUBSCRIPTION_URL = "https://sub.vpn.example"
PAY_URL = "https://pay.example/invoice"

# Merchant methods of the example shop and their titles; the minimum is the same for all.
MERCHANT_METHODS = {"card": "Банковская карта", "sbp": "СБП"}
MERCHANT_MIN_KOP = 10_000

BASE_TARIFF = TariffGroup(
    id="base",
    title="Базовый",
    options=(
        TariffOption(id="base-30", days=30, months=1, price_kop=19_900, price_stars=150),
        TariffOption(
            id="base-90", days=90, months=3, discount_percent=10, price_kop=53_700, price_stars=400
        ),
    ),
    devices=DeviceTerms(included=3, extra_price_kop=5_000, max_devices=10),
    tier_level=0,
)
PLUS_TARIFF = TariffGroup(
    id="plus",
    title="Плюс",
    options=(TariffOption(id="plus-30", days=30, months=1, price_kop=29_900, price_stars=220),),
    devices=DeviceTerms(included=5, extra_price_kop=5_000, max_devices=10),
    tier_level=1,
)
TARIFFS = (BASE_TARIFF, PLUS_TARIFF)


def settings() -> ShopSettings:
    """Settings of the standard shop: everything the contracts touch is switched on."""
    return ShopSettings.model_validate(
        {
            "brand": {"name": BRAND},
            "trial": {"days": 3},
            "payments": {
                "methods": {method: True for method in MERCHANT_METHODS},
                "stars_enabled": True,
                "stars_rate": "1.5",
            },
            "referrals": {
                "enabled": True,
                "levels": "10, 3, 1",
                "withdrawal": {"enabled": True, "methods": "card sbp"},
            },
            "balance": {"enabled": False},
        }
    )


def legal_set(version: int = 1) -> LegalSet:
    """Published terms and policy of the example shop."""

    def document(kind: str) -> LegalDocument:
        return LegalDocument(
            id=f"{kind}-v{version}",
            kind=kind,  # type: ignore[arg-type]
            version=version,
            template_version=1,
            conditions_hash=f"{kind}-conditions-1",
            url=f"{LEGAL_URL}/{kind}/v{version}",
            effective_at=T0,
        )

    return LegalSet(terms=document("terms"), policy=document("policy"))
