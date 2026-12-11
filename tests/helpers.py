from types import SimpleNamespace


class FakeBot:
    id = 123456

    def __init__(self, failure=None):
        self.calls = 0
        self.failure = failure

    async def send_message(self, *args, **kwargs):
        self.calls += 1
        if self.failure:
            raise self.failure
        return SimpleNamespace(message_id=55)


def signed_payment(
    provider, order_id, provider_id="42", amount="100.00", currency="RUB", status=None
):
    import hashlib
    import hmac
    import json

    from shop_bot.integrations.payments import heleket

    if provider == "cryptobot":
        data = dict(
            update_type="invoice_paid",
            payload=dict(
                payload=order_id,
                invoice_id=provider_id,
                status=status or "paid",
                currency_type="fiat",
                fiat=currency,
                amount=amount,
            ),
        )
        raw = json.dumps(data).encode()
        signature = hmac.new(
            hashlib.sha256(b"test-secret").digest(), raw, hashlib.sha256
        ).hexdigest()
    elif provider == "platega":
        data = dict(
            id=provider_id,
            payload=order_id,
            amount=amount,
            currency=currency,
            status=status or "CONFIRMED",
        )
        raw = json.dumps(data).encode()
        signature = {
            "X-MerchantId": "11111111-1111-4111-8111-111111111111",
            "X-Secret": "test-secret",
        }
    else:
        data = dict(
            order_id=order_id,
            type="payment",
            uuid=provider_id,
            status=status or "paid",
            currency=currency,
            amount=amount,
            additional_data="Unicode Привет / slash",
        )
        data["sign"] = heleket.sign(heleket.serialize(data), "test-secret")
        raw = heleket.serialize(data).encode()
        signature = ""
    return data, raw, signature


def migration_head():
    """Alembic head revision of the shop schema, read from the migration scripts."""
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    import vless_shopbot_infrastructure.migrations as migrations

    config = Config()
    config.set_main_option("script_location", str(Path(migrations.__file__).resolve().parent))
    return ScriptDirectory.from_config(config).get_current_head()
