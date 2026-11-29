"""Official payment wire contracts, isolated from live networks and funds."""

import hashlib
import hmac
import json
from decimal import Decimal

import httpx
import pytest

from shop_bot.db import commerce
from shop_bot.db.settings import update_setting
from shop_bot.integrations.payments import PROVIDERS, cryptobot, heleket
from shop_bot.integrations.payments.common import PaymentError, PaymentRejected, minor
from shop_bot.services import orders

EXTERNAL = "11111111-1111-4111-8111-111111111111"


def mock_http(monkeypatch, handler):
    from shop_bot.integrations.payments import common

    original = httpx.AsyncClient
    monkeypatch.setattr(
        common.httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs),
    )


def response(provider):
    if provider == "cryptobot":
        return {
            "ok": True,
            "result": {"invoice_id": 42, "bot_invoice_url": "https://pay.example/invoice"},
        }
    if provider == "heleket":
        return {"state": 0, "result": {"uuid": EXTERNAL, "url": "https://pay.example/invoice"}}
    return {
        "transactionId": EXTERNAL,
        "status": "PENDING",
        "url": "https://pay.example/invoice",
        "expiresIn": "00:15:00",
        "rate": "91.2",
    }


async def test_create_wire_contract(customer, payment_provider, monkeypatch):
    provider = payment_provider
    order = orders.create_order(customer, 1, "new", 0, provider)
    seen = []

    def handle(request):
        seen.append(request)
        data = json.loads(request.content, parse_float=Decimal)
        if provider == "platega":
            assert request.url.path == "/v2/transaction/process"
            assert request.headers["X-MerchantId"] == EXTERNAL
            assert request.headers["X-Secret"] == "test-secret"
            assert data["paymentDetails"] == dict(amount=100, currency="RUB")
            assert data["orderId"] == data["payload"] == order["id"]
            assert "id" not in data and "paymentMethod" not in data
            assert data["metadata"]["userId"] == str(customer)
        elif provider == "cryptobot":
            assert request.url == "https://pay.crypt.bot/api/createInvoice"
            assert request.headers["Crypto-Pay-API-Token"] == "test-secret"
            assert data["amount"] == "100.00" and data["fiat"] == "RUB"
            assert data["payload"] == order["id"] and data["expires_in"] == 3600
        else:
            assert request.url == "https://api.heleket.com/v1/payment"
            assert request.headers["merchant"] == EXTERNAL
            expected = hashlib.md5(
                __import__("base64").b64encode(request.content) + b"test-secret"
            ).hexdigest()
            assert request.headers["sign"] == expected
            assert data["amount"] == "100.00" and data["order_id"] == order["id"]
            assert data["accuracy_payment_percent"] == 0
        return httpx.Response(200, json=response(provider))

    mock_http(monkeypatch, handle)
    invoice = await PROVIDERS[provider].create_invoice(order)
    assert invoice.url == "https://pay.example/invoice" and len(seen) == 1


@pytest.mark.parametrize(
    "failure", ["rejected", "unauthorized", "timeout", "malformed", "invalid_url", "server_error"]
)
async def test_create_failures_are_sanitized_and_never_retried(
    customer, payment_provider, monkeypatch, failure
):
    calls = []

    def handle(request):
        calls.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("SECRET https://provider.example/private")
        if failure == "unauthorized":
            return httpx.Response(401, text="SECRET")
        if failure == "server_error":
            return httpx.Response(503, text="SECRET")
        if failure == "rejected":
            return httpx.Response(400, text="SECRET")
        if failure == "malformed":
            return httpx.Response(200, json={"not_an_invoice": True})
        data = response(payment_provider)
        target = data.get("result", data)
        target["bot_invoice_url" if payment_provider == "cryptobot" else "url"] = (
            "javascript:SECRET"
        )
        return httpx.Response(200, json=data)

    mock_http(monkeypatch, handle)
    order = orders.create_order(customer, 1, "new", 0, payment_provider)
    with pytest.raises(PaymentError) as error:
        await PROVIDERS[payment_provider].create_invoice(order)
    assert "SECRET" not in str(error.value) and len(calls) == 1
    if failure in ("rejected", "unauthorized"):
        assert isinstance(error.value, PaymentRejected)


@pytest.mark.parametrize(
    "environment,host", [("mainnet", "pay.crypt.bot"), ("testnet", "testnet-pay.crypt.bot")]
)
async def test_cryptobot_environment_is_explicit(
    customer, payment_credentials, monkeypatch, environment, host
):
    update_setting("cryptobot_environment", environment)

    def handle(request):
        assert request.url.host == host
        return httpx.Response(200, json=response("cryptobot"))

    mock_http(monkeypatch, handle)
    await cryptobot.create_invoice(orders.create_order(customer, 1, "new", 0, "cryptobot"))


async def test_status_lookup_wire_contract(customer, payment_provider, monkeypatch):
    provider = payment_provider
    order = orders.create_order(customer, 1, "new", 0, provider)
    commerce.attach_provider(order["id"], EXTERNAL if provider != "cryptobot" else "42")
    order = commerce.get_order(order["id"])

    def handle(request):
        if provider == "cryptobot":
            assert (
                request.url.path == "/api/getInvoices" and request.url.params["invoice_ids"] == "42"
            )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "items": [
                            dict(
                                invoice_id=42,
                                payload=order["id"],
                                amount="100",
                                fiat="RUB",
                                currency_type="fiat",
                                status="expired",
                                bot_invoice_url="https://pay.example/42",
                            )
                        ]
                    },
                },
            )
        if provider == "platega":
            assert request.url.path == "/transaction/" + EXTERNAL
            assert request.headers["X-Secret"] == "test-secret"
            return httpx.Response(
                200,
                json=dict(
                    id=EXTERNAL,
                    status="CONFIRMED",
                    paymentDetails=dict(amount=100, currency="RUB"),
                    payload=order["id"],
                ),
            )
        assert request.url.path == "/v1/payment/info"
        assert json.loads(request.content) == dict(order_id=order["id"])
        return httpx.Response(
            200,
            json={
                "state": 0,
                "result": dict(
                    uuid=EXTERNAL,
                    order_id=order["id"],
                    amount="100",
                    currency="RUB",
                    payment_status="cancel",
                    url="https://pay.example/invoice",
                ),
            },
        )

    mock_http(monkeypatch, handle)
    event, _ = await PROVIDERS[provider].get_payment(order)
    assert (
        event.status == {"cryptobot": "expired", "platega": "paid", "heleket": "canceled"}[provider]
    )
    assert event.order_id == order["id"] and event.amount_minor == 10000


def test_cryptobot_authenticates_raw_bytes_not_reserialized_json(payment_credentials):
    raw = b'{ "update_type" : "invoice_paid", "payload": {"invoice_id":42,"payload":"local","amount":"1.00","fiat":"RUB","currency_type":"fiat","status":"paid"} }'
    signature = hmac.new(hashlib.sha256(b"test-secret").digest(), raw, hashlib.sha256).hexdigest()
    auth = {"crypto-pay-api-signature": signature}
    event = cryptobot.webhook({"payload": "untrusted parsed substitution"}, raw, auth)
    assert event.order_id == "local"
    with pytest.raises(PaymentError):
        cryptobot.webhook({}, raw.replace(b"1.00", b"2.00"), auth)
    with pytest.raises(PaymentError):
        cryptobot.webhook({}, json.dumps(json.loads(raw)).encode(), auth)


def test_heleket_php_serialization_independent_digest():
    # PHP JSON_UNESCAPED_UNICODE, insertion order and escaped slashes are contractual.
    data = {"order_id": "local", "amount": "1.00", "note": "Привет / path"}
    raw = '{"order_id":"local","amount":"1.00","note":"Привет \\/ path"}'
    import base64

    signature = hashlib.md5(base64.b64encode(raw.encode()) + b"key").hexdigest()
    assert heleket.verify_signature(data | {"sign": signature}, "key")
    assert not heleket.verify_signature(data | {"amount": "2.00", "sign": signature}, "key")


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "0.001", str(2**63), "broken", None])
def test_money_rejects_noncanonical_values(value):
    with pytest.raises(PaymentError):
        minor(value)


@pytest.mark.parametrize(
    "provider,payload",
    [
        ("cryptobot", {"ok": False, "error": {"name": "AUTH_ERROR"}}),
        ("heleket", {"state": 1, "message": "rejected"}),
    ],
)
async def test_provider_level_rejection_is_explicit(
    customer, payment_credentials, monkeypatch, provider, payload
):
    mock_http(monkeypatch, lambda request: httpx.Response(200, json=payload))
    with pytest.raises(PaymentRejected):
        await PROVIDERS[provider].create_invoice(
            orders.create_order(customer, 1, "new", 0, provider)
        )
