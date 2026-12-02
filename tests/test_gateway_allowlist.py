"""The active application and copied bot share the same three checkout gateway identities."""

from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace

import pytest

from shop_bot.integrations.payments import CHECKOUT_PROVIDERS, PROVIDERS, WEBHOOK_PROVIDERS
from sunrise_core.errors import DomainError
from sunrise_infrastructure.billing import Billing, VerifiedPayment
from sunrise_infrastructure.commerce import Commerce, validate_payment_methods
from sunrise_infrastructure.providers import provider_checkout_url
from sunrise_infrastructure.settings import Settings, validate_payment_hosts


def methods():
    return {
        "version": 1,
        "minimum_subscription_amount": "1.00",
        "methods": [
            {
                "id": name,
                "label": module.LABEL,
                "provider": name,
                "provider_method": name,
                "discount_percent": "0",
                "enabled": True,
                "currencies": ["RUB"],
                "mapping_contract": "v1",
            }
            for name, module in CHECKOUT_PROVIDERS.items()
        ],
    }


def test_native_imports_and_registry():
    import sunrise_bot.runtime
    import sunrise_worker.main

    assert sunrise_bot.runtime and sunrise_worker.main
    assert set(CHECKOUT_PROVIDERS) == {"platega", "cryptobot", "telegram_stars"}
    # Heleket only confirms invoices created before 3.0.0, through its old callback route.
    assert set(WEBHOOK_PROVIDERS) == {"platega", "cryptobot", "heleket"}
    assert set(PROVIDERS) == set(CHECKOUT_PROVIDERS) | set(WEBHOOK_PROVIDERS)
    assert validate_payment_methods(methods()) == methods()


@pytest.mark.parametrize("field", ["id", "provider", "provider_method"])
def test_method_identity_cannot_select_another_gateway(field):
    config = methods()
    config["methods"][0][field] = "unsupported"
    with pytest.raises(DomainError) as error:
        validate_payment_methods(config)
    assert error.value.code == "payment_policy_invalid"


def test_native_methods_hide_unconfigured_gateways(monkeypatch):
    commerce = Commerce.__new__(Commerce)
    commerce.runtime_policy = None
    config = methods()
    commerce._setting = lambda *args: config
    monkeypatch.setattr(
        "shop_bot.services.payments.payment_methods",
        lambda: {"platega": True, "cryptobot": False, "telegram_stars": True},
    )
    assert [item["id"] for item in commerce._payment_methods_in(None)] == [
        "platega",
        "telegram_stars",
    ]
    with pytest.raises(DomainError) as error:
        commerce._payment_method_in(None, "cryptobot", "RUB")
    assert error.value.code == "payment_method_unavailable"
    config = deepcopy(config)
    config["methods"][0]["id"] = "historical-gateway"
    assert commerce._payment_methods_in(None) == []


@pytest.mark.parametrize("provider", ["platega", "cryptobot", "heleket"])
def test_native_webhook_urls_follow_active_routes(provider):
    config = Settings.model_construct(webhook_base_url="https://shop.example")
    assert config.webhook_url(provider) == f"https://shop.example/{provider}-webhook"
    assert provider_checkout_url("https://pay.example/invoice", provider, ["pay.example"])
    assert provider_checkout_url("https://evil.example/invoice", provider, ["pay.example"]) is None


def test_unknown_gateway_cannot_gain_a_webhook_or_payment_link():
    config = Settings.model_construct(webhook_base_url="https://shop.example")
    with pytest.raises(ValueError):
        config.webhook_url("unsupported")
    assert (
        provider_checkout_url("https://pay.example/invoice", "unsupported", ["pay.example"]) is None
    )
    assert provider_checkout_url("https://pay.example/invoice", {}, ["pay.example"]) is None
    with pytest.raises(ValueError):
        validate_payment_hosts({"unsupported": ["pay.example"]})
    with pytest.raises(ValueError):
        validate_payment_hosts({"platega": ["*.example"]})


def test_native_accounting_rejects_unknown_gateway_before_database_access():
    commerce = SimpleNamespace(db=None)
    billing = Billing(commerce, "merchant", "sandbox")
    fact = VerifiedPayment(
        "unsupported", "external", "merchant", "sandbox", "order", Decimal(1), "RUB", None
    )
    with pytest.raises(DomainError) as error:
        billing.accept(fact)
    assert error.value.code == "payment_provider_unsupported"
    with pytest.raises(DomainError) as error:
        billing.record_settlement("external", "operation", None, None, None, None)
    assert error.value.code == "payment_provider_required"
    with pytest.raises(DomainError) as error:
        billing.refund("external", "operation", Decimal(1), None)
    assert error.value.code == "payment_provider_required"
