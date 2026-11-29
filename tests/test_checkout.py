import json

import pytest

from shop_bot.core.exceptions import ServiceError
from shop_bot.db.session import connect
from shop_bot.db.settings import update_setting
from shop_bot.integrations.payments import cryptobot, heleket
from shop_bot.integrations.payments.common import PaymentError
from shop_bot.services.payments import checkout


@pytest.mark.parametrize("provider,module", [("cryptobot", cryptobot), ("heleket", heleket)])
async def test_checkout_uses_saved_order_and_provider_formats(
    customer, provider, module, monkeypatch
):
    for key, value in dict(
        cryptobot_token="crypto",
        heleket_merchant_id="11111111-1111-4111-8111-111111111111",
        heleket_api_key="heleket",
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
        return {"state": 0, "result": {"uuid": "external", "url": "https://pay.example"}}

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
        raw = calls[0][2]["content"].decode()
        assert calls[0][2]["headers"]["sign"] == heleket.sign(raw, "heleket")
        assert json.loads(raw)["order_id"] == row["id"]


async def test_checkout_records_provider_failure(customer, monkeypatch):
    update_setting("cryptobot_token", "crypto")

    async def failure(order):
        raise PaymentError("secret from provider")

    monkeypatch.setattr(cryptobot, "create_invoice", failure)
    with pytest.raises(ServiceError):
        await checkout(customer, dict(plan_id=1, action="new", key_id=0), "cryptobot")
    with connect() as conn:
        assert conn.execute("SELECT status FROM payments").fetchone()[0] == "invoice_unknown"
