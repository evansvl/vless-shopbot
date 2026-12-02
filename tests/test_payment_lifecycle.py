"""Payment-state ordering, durable provider recovery and exact accounting."""

import asyncio
import json
from decimal import Decimal

import pytest
from helpers import signed_payment
from werkzeug.datastructures import MultiDict

from shop_bot.core.exceptions import ProvisioningError, ServiceError
from shop_bot.db import catalog, commerce, payment_events, payment_recovery, provisioning
from shop_bot.db.repositories import get_user
from shop_bot.db.session import connect
from shop_bot.db.settings import get_setting, update_setting
from shop_bot.integrations.payments import CHECKOUT_PROVIDERS, PROVIDERS
from shop_bot.integrations.payments.common import Invoice, PaymentError, PaymentEvent
from shop_bot.services import orders, payments, subscriptions
from shop_bot.services.payment_recovery import recover_invoices
from shop_bot.services.settings import public_settings, save_settings


async def test_success_after_cancellation_and_late_failures_are_monotonic(
    customer, remote, payment_provider
):
    provider = payment_provider
    order = orders.create_order(customer, 1, "new", 0, provider)
    canceled = {"platega": "CANCELED", "cryptobot": "expired", "heleket": "cancel"}[provider]
    if provider != "cryptobot":
        await payments.accept_webhook(
            provider, *signed_payment(provider, order["id"], status=canceled)
        )
        assert commerce.get_order(order["id"])["status"] == "canceled"
    else:
        payment_events.apply(provider, PaymentEvent("42", order["id"], 10000, "RUB", "expired"))
    await payments.accept_webhook(provider, *signed_payment(provider, order["id"]))
    await subscriptions.recover_payments()
    for status in ("pending", "canceled", "expired", "payment_failed", "paid"):
        payment_events.apply(provider, PaymentEvent("42", order["id"], 10000, "RUB", status))
    assert commerce.get_order(order["id"])["status"] == "fulfilled"
    assert commerce.get_order(order["id"])["provider_status"] == "paid"
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM transactions").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM notifications").fetchone()[0] == 1


@pytest.mark.parametrize(
    "problem", ["wrong_amount", "wrong_currency", "unknown_order", "wrong_external_id"]
)
async def test_invalid_provider_facts_cannot_mutate_checkout(customer, payment_provider, problem):
    provider = payment_provider
    order = orders.create_order(customer, 1, "new", 0, provider)
    commerce.attach_provider(order["id"], "42")
    kwargs = dict(provider_id="42", amount="100", currency="RUB")
    order_id = order["id"]
    if problem == "wrong_amount":
        kwargs["amount"] = "99.99"
    if problem == "wrong_currency":
        kwargs["currency"] = "USD"
    if problem == "unknown_order":
        order_id = "not-a-checkout"
    if problem == "wrong_external_id":
        kwargs["provider_id"] = "other"
    before = commerce.get_order(order["id"])
    with pytest.raises((ServiceError, PaymentError)):
        await payments.accept_webhook(provider, *signed_payment(provider, order_id, **kwargs))
    assert commerce.get_order(order["id"]) == before
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM payment_events").fetchone()[0] == 0


async def test_platega_callback_without_payload_requires_known_external_id(
    customer, payment_credentials
):
    order = orders.create_order(customer, 1, "new", 0, "platega")
    data, _, headers = signed_payment("platega", None)
    data.pop("payload")
    raw = json.dumps(data).encode()
    with pytest.raises(ServiceError):
        await payments.accept_webhook("platega", data, raw, headers)
    commerce.attach_provider(order["id"], "42")
    await payments.accept_webhook("platega", data, raw, headers)
    assert commerce.get_order(order["id"])["status"] == "paid"


@pytest.mark.parametrize("fulfilled", [False, True])
@pytest.mark.parametrize(
    "provider,status",
    [
        ("platega", "CHARGEBACKED"),
        ("heleket", "refund_paid"),
        ("heleket", "refund_process"),
        ("heleket", "locked"),
    ],
)
async def test_refunds_are_durable_idempotent_review_without_destructive_revoke(
    customer, remote, payment_credentials, provider, status, fulfilled
):
    order = orders.create_order(customer, 1, "new", 0, provider)
    await payments.accept_webhook(provider, *signed_payment(provider, order["id"]))
    if fulfilled:
        await subscriptions.recover_payments()
    args = signed_payment(provider, order["id"], status=status)
    await asyncio.gather(*(payments.accept_webhook(provider, *args) for _ in range(8)))
    await payments.accept_webhook(provider, *signed_payment(provider, order["id"]))
    await subscriptions.recover_payments()
    row = commerce.get_order(order["id"])
    assert row["review_required"] == 1
    assert row["status"] == ("fulfilled" if fulfilled else "manual_review")
    assert len(remote.users) == int(fulfilled)
    if fulfilled:
        assert remote.users[1]["status"] == "ACTIVE"
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM payment_events").fetchone()[0] == 2


async def test_chargeback_during_remote_write_blocks_local_commit_and_records_review(
    customer, remote, payment_credentials, monkeypatch
):
    provider = "platega"
    order = orders.create_order(customer, 1, "new", 0, provider)
    commerce.confirm_payment(order["id"], provider, "42", 10000, "RUB")
    original = provisioning.bind_operation

    def chargeback(*args):
        original(*args)
        payment_events.apply(provider, PaymentEvent("42", order["id"], 10000, "RUB", "chargeback"))

    monkeypatch.setattr(provisioning, "bind_operation", chargeback)
    with pytest.raises(ProvisioningError):
        await subscriptions.fulfill(order["id"])
    assert commerce.get_order(order["id"])["status"] == "manual_review"
    assert len(remote.users) == 1  # The external write cannot be rolled back by SQLite.
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM subscriptions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM transactions").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM notifications").fetchone()[0] == 0


async def test_recovery_uses_status_lookup_without_creating_again(
    customer, payment_provider, monkeypatch
):
    provider = payment_provider
    order = orders.create_order(customer, 1, "new", 0, provider)
    commerce.claim_invoice(order["id"])
    if provider != "heleket":
        commerce.attach_invoice(order["id"], Invoice("42", "https://pay.example/invoice"))
    calls = []

    async def lookup(saved):
        calls.append(saved["id"])
        return PaymentEvent("42", saved["id"], 10000, "RUB", "paid"), Invoice(
            "42", "https://pay.example/invoice"
        )

    async def forbidden(*args):
        raise AssertionError("ambiguous create repeated")

    monkeypatch.setattr(PROVIDERS[provider], "get_payment", lookup)
    monkeypatch.setattr(PROVIDERS[provider], "create_invoice", forbidden)
    with connect() as conn:
        conn.execute("UPDATE payments SET next_poll=0")
    await recover_invoices()
    assert calls == [order["id"]]
    assert commerce.get_order(order["id"])["status"] == "paid"
    assert commerce.get_order(order["id"])["invoice_url"] == "https://pay.example/invoice"


async def test_unresolvable_create_quarantines_without_new_invoice(
    customer, payment_provider, monkeypatch
):
    if payment_provider == "heleket":
        return
    order = orders.create_order(customer, 1, "new", 0, payment_provider)
    commerce.claim_invoice(order["id"])
    with connect() as conn:
        conn.execute("UPDATE payments SET next_poll=0")
    await recover_invoices()
    assert commerce.get_order(order["id"])["status"] == "reconciliation_required"
    # Even hours later a valid authenticated payment can recover this order.
    await payments.accept_webhook(payment_provider, *signed_payment(payment_provider, order["id"]))
    assert commerce.get_order(order["id"])["status"] == "paid"


async def test_recovery_backoff_is_durable_bounded_and_does_not_starve_other_providers(
    customer, payment_provider, monkeypatch
):
    bad = orders.create_order(customer, 1, "new", 0, payment_provider)
    good_provider = "heleket" if payment_provider != "heleket" else "cryptobot"
    good = orders.create_order(customer, 1, "new", 0, good_provider)
    for order in (bad, good):
        commerce.attach_provider(order["id"], order["id"])

    async def failure(order):
        raise PaymentError("outage")

    async def success(order):
        return PaymentEvent(order["id"], order["id"], 10000, "RUB", "paid"), None

    monkeypatch.setattr(PROVIDERS[payment_provider], "get_payment", failure)
    monkeypatch.setattr(PROVIDERS[good_provider], "get_payment", success)
    await recover_invoices()
    assert commerce.get_order(good["id"])["status"] == "paid"
    row = commerce.get_order(bad["id"])
    assert row["poll_attempts"] == 1 and row["next_poll"] > 0
    await recover_invoices()
    assert commerce.get_order(bad["id"])["poll_attempts"] == 1
    with connect() as conn:
        conn.execute(
            "UPDATE payments SET next_poll=0,poll_attempts=? WHERE id=?",
            (payment_recovery.MAX_ATTEMPTS, bad["id"]),
        )
    await recover_invoices()
    assert commerce.get_order(bad["id"])["status"] == "reconciliation_required"


async def test_configuration_changes_cannot_mix_accounts_or_networks(
    customer, payment_provider, monkeypatch
):
    provider = payment_provider

    async def create(order):
        return Invoice("42", "https://pay.example/42")

    monkeypatch.setattr(PROVIDERS[provider], "create_invoice", create)
    data = dict(plan_id=1, action="new", key_id=0, checkout_key="stable")
    if provider in CHECKOUT_PROVIDERS:
        await payments.checkout(customer, data, provider)
    else:
        # Heleket opens no new invoices: this is one created before 3.0.0, still awaiting payment.
        order = orders.create_order(
            customer,
            1,
            "new",
            0,
            provider,
            checkout_key="stable",
            provider_context=payments.provider_context(provider),
        )
        commerce.attach_invoice(order["id"], await create(order))
        commerce.set_payment_state(order["id"], "pending")
    key = {
        "platega": "platega_secret",
        "cryptobot": "cryptobot_environment",
        "heleket": "heleket_api_key",
    }[provider]
    update_setting(key, "testnet" if provider == "cryptobot" else "changed-secret")
    with pytest.raises(ServiceError):
        await payments.checkout(customer, data, provider)
    args = signed_payment(provider, commerce.checkout_order("stable", customer)["id"])
    with pytest.raises((ServiceError, PaymentError)):
        await payments.accept_webhook(provider, *args)
    assert commerce.checkout_order("stable", customer)["status"] == "pending"


def test_settings_partial_credentials_do_not_expose_secrets_or_break_startup():
    update_setting("platega_secret", "private-value")
    save_settings(MultiDict(dict(platega_secret="   ", cryptobot_environment="testnet")))
    assert get_setting("platega_secret") == "private-value"
    assert "platega_secret" not in public_settings()
    assert payments.payment_methods() == dict(platega=False, cryptobot=False, telegram_stars=False)
    assert all(payments.payment_diagnostics().values())
    with pytest.raises(ServiceError):
        save_settings(MultiDict(dict(cryptobot_environment="fallback")))
    with pytest.raises(ServiceError):
        save_settings(MultiDict(dict(platega_merchant_id="bad")))


async def test_price_snapshot_and_minor_accounting_are_exact(customer, remote, payment_provider):
    catalog.save_plan(
        dict(
            plan_id=1,
            plan_name="tiny",
            months="1",
            price="0.29",
            internal_squads="11111111-1111-4111-8111-111111111111",
        )
    )
    order = orders.create_order(customer, 1, "new", 0, payment_provider)
    catalog.save_plan(
        dict(
            plan_id=1,
            plan_name="new price",
            months="1",
            price="199.99",
            internal_squads="11111111-1111-4111-8111-111111111111",
        )
    )
    assert order["amount_minor"] == 29
    await payments.accept_webhook(
        payment_provider, *signed_payment(payment_provider, order["id"], amount="0.29")
    )
    await subscriptions.fulfill(order["id"])
    assert get_user(customer)["total_spent"] == Decimal("0.29")
    with connect() as conn:
        assert conn.execute("SELECT total_spent_minor FROM users").fetchone()[0] == 29
        assert conn.execute("SELECT amount_rub_minor FROM transactions").fetchone()[0] == 29


async def test_slow_provider_cannot_occupy_another_providers_recovery_workers(
    customer, payment_provider, monkeypatch
):
    stalled, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    provider = payment_provider
    other = "heleket" if provider != "heleket" else "platega"
    for _ in range(12):
        order = orders.create_order(customer, 1, "new", 0, provider)
        commerce.attach_provider(order["id"], order["id"])
    good = orders.create_order(customer, 1, "new", 0, other)
    commerce.attach_provider(good["id"], "42")

    async def slow(order):
        stalled.set()
        await release.wait()
        raise PaymentError("temporary outage")

    async def fast(order):
        completed.set()
        return PaymentEvent("42", order["id"], 10000, "RUB", "paid"), None

    monkeypatch.setattr(PROVIDERS[provider], "get_payment", slow)
    monkeypatch.setattr(PROVIDERS[other], "get_payment", fast)
    task = asyncio.create_task(recover_invoices())
    try:
        await asyncio.wait_for(stalled.wait(), 2)
        await asyncio.wait_for(completed.wait(), 2)
    finally:
        release.set()
        await task
    assert commerce.get_order(good["id"])["status"] == "paid"


def test_webhook_http_routes_authenticate_before_durable_confirmation(customer, payment_provider):
    from shop_bot.bot_controller import BotController
    from shop_bot.web.app import create_webhook_app

    app = create_webhook_app(BotController())
    client = app.test_client()
    order = orders.create_order(customer, 1, "new", 0, payment_provider)
    data, raw, signature = signed_payment(payment_provider, order["id"])
    headers = signature if isinstance(signature, dict) else {"crypto-pay-api-signature": signature}
    assert (
        client.post(
            "/" + payment_provider + "-webhook",
            data=raw,
            content_type="application/json",
            headers=headers,
        ).status_code
        == 200
    )
    assert commerce.get_order(order["id"])["status"] == "paid"
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM subscriptions").fetchone()[0] == 0
    for _ in range(3):
        assert (
            client.post(
                "/" + payment_provider + "-webhook",
                data=raw,
                content_type="application/json",
                headers=headers,
            ).status_code
            == 200
        )


@pytest.mark.parametrize(
    "status",
    [
        "fail",
        "cancel",
        "system_fail",
        "wrong_amount",
        "wrong_amount_waiting",
        "check",
        "confirm_check",
        "paid_over",
    ],
)
async def test_heleket_documented_status_mapping(customer, payment_credentials, status):
    order = orders.create_order(customer, 1, "new", 0, "heleket")
    await payments.accept_webhook("heleket", *signed_payment("heleket", order["id"], status=status))
    expected = {
        "fail": "payment_failed",
        "cancel": "canceled",
        "system_fail": "payment_failed",
        "wrong_amount": "payment_failed",
        "paid_over": "paid",
    }.get(status, "pending")
    assert commerce.get_order(order["id"])["status"] == expected


async def test_provisioning_retry_limit_records_the_final_failure_and_cannot_be_reset_by_webhook(
    customer, remote, payment_provider
):
    order = orders.create_order(customer, 1, "new", 0, payment_provider)
    await payments.accept_webhook(payment_provider, *signed_payment(payment_provider, order["id"]))
    with connect() as conn:
        conn.execute("UPDATE payments SET attempts=19 WHERE id=?", (order["id"],))
    remote.fail_writes = True
    await subscriptions.recover_payments()
    row = commerce.get_order(order["id"])
    assert row["status"] == "manual_review" and row["attempts"] == 20
    assert row["error"] == "ProvisioningRetriesExhausted"
    await payments.accept_webhook(payment_provider, *signed_payment(payment_provider, order["id"]))
    assert commerce.get_order(order["id"])["status"] == "manual_review"
    remote.fail_writes = False
    await subscriptions.recover_payments()
    assert not remote.users


@pytest.mark.parametrize("discount", ["-10", "100", "110", "NaN", "Infinity", "broken"])
def test_corrupt_discount_cannot_change_the_charged_price(customer, discount):
    update_setting("referral_discount", discount)
    user = get_user(customer) | {"referred_by": 200}
    with pytest.raises(ServiceError):
        orders.price_for_user(user, catalog.get_plan_by_id(1))


@pytest.mark.parametrize("amount,label", [("100", "100"), ("199.99", "199.99"), ("0.29", "0.29")])
@pytest.mark.parametrize("action", ["new", "extend"])
def test_tariff_button_preserves_exact_price_and_existing_callback(amount, label, action):
    from shop_bot.bot.keyboards import create_plans_keyboard

    keyboard = create_plans_keyboard(
        [dict(plan_id=1, plan_name="Month", price=Decimal(amount))], action, 2
    )
    button = keyboard.inline_keyboard[0][0]
    assert button.text == f"Month - {label} RUB"
    assert button.callback_data == f"buy_1_{action}_2"


async def test_heleket_pending_lookup_resolves_creation_ambiguity(
    customer, payment_credentials, monkeypatch
):
    order = orders.create_order(customer, 1, "new", 0, "heleket")
    commerce.claim_invoice(order["id"])
    commerce.set_payment_state(order["id"], "invoice_unknown", "PaymentUnavailable")

    async def lookup(saved):
        return PaymentEvent("42", saved["id"], 10000, "RUB", "pending"), Invoice(
            "42", "https://pay.example/42"
        )

    monkeypatch.setattr(PROVIDERS["heleket"], "get_payment", lookup)
    with connect() as conn:
        conn.execute("UPDATE payments SET next_poll=0")
    await recover_invoices()
    row = commerce.get_order(order["id"])
    assert row["status"] == row["provider_status"] == "pending"
    assert row["provider_id"] == "42" and row["error"] is None
    assert row["invoice_url"] == "https://pay.example/42"
