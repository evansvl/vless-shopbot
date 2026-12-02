import json

import pytest

from shop_bot.core.exceptions import ServiceError
from shop_bot.db.session import connect
from shop_bot.db.settings import update_setting
from shop_bot.integrations.payments import cryptobot, heleket, platega
from shop_bot.integrations.payments.common import PaymentError
from shop_bot.services.payments import checkout


@pytest.mark.parametrize("provider,module", [("cryptobot", cryptobot), ("platega", platega)])
async def test_checkout_uses_saved_order_and_provider_formats(
    customer, provider, module, monkeypatch
):
    for key, value in dict(
        cryptobot_token="crypto",
        platega_merchant_id="11111111-1111-4111-8111-111111111111",
        platega_secret="platega",
        telegram_bot_username="shop_bot",
    ).items():
        update_setting(key, value)
    calls = []

    async def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if provider == "cryptobot":
            return {
                "ok": True,
                "result": {"invoice_id": 42, "bot_invoice_url": "https://pay.example"},
            }
        return {"status": "PENDING", "transactionId": "external", "url": "https://pay.example"}

    monkeypatch.setattr(module, "request_json", request)
    invoice = await checkout(
        customer, dict(plan_id=1, action="new", key_id=0, final_price=0.01), provider
    )
    assert invoice.url == "https://pay.example"
    with connect() as conn:
        row = dict(conn.execute("SELECT * FROM payments").fetchone())
    assert row["amount_minor"] == 10000
    assert row["provider_id"] == invoice.id
    payload = calls[0][2].get("json")
    if provider == "cryptobot":
        assert payload["payload"] == row["id"] and payload["fiat"] == "RUB"
    else:
        sent = json.loads(calls[0][2]["content"])
        assert calls[0][2]["headers"]["X-Secret"] == "platega"
        assert sent["payload"] == sent["orderId"] == row["id"]
        assert sent["paymentDetails"] == {"amount": 100.0, "currency": "RUB"}


async def test_heleket_opens_no_new_invoices(customer, monkeypatch):
    # Heleket keeps only the callback routes of invoices created before 3.0.0.
    update_setting("heleket_merchant_id", "11111111-1111-4111-8111-111111111111")
    update_setting("heleket_api_key", "heleket")

    async def request(*args, **kwargs):
        raise AssertionError("Heleket must not be called for a new invoice")

    monkeypatch.setattr(heleket, "request_json", request)
    with pytest.raises(ServiceError):
        await checkout(customer, dict(plan_id=1, action="new", key_id=0), "heleket")
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM payments").fetchone()[0] == 0


async def test_checkout_records_provider_failure(customer, monkeypatch):
    update_setting("cryptobot_token", "crypto")

    async def failure(order):
        raise PaymentError("secret from provider")

    monkeypatch.setattr(cryptobot, "create_invoice", failure)
    with pytest.raises(ServiceError):
        await checkout(customer, dict(plan_id=1, action="new", key_id=0), "cryptobot")
    with connect() as conn:
        assert conn.execute("SELECT status FROM payments").fetchone()[0] == "invoice_unknown"
