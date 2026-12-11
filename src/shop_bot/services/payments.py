"""Provider-neutral checkout creation and authenticated payment confirmation."""

import logging

from shop_bot.core.asyncio import run_sync
from shop_bot.core.exceptions import ServiceError
from shop_bot.db import commerce, payment_events
from shop_bot.integrations.payments import CHECKOUT_PROVIDERS, PROVIDERS
from shop_bot.integrations.payments.common import Invoice, PaymentError, PaymentRejected
from shop_bot.integrations.payments.config import load
from shop_bot.services import orders

log = logging.getLogger(__name__)


def payment_diagnostics():
    diagnostics = {}
    for name, module in CHECKOUT_PROVIDERS.items():
        try:
            load(module.Config)
            diagnostics[name] = None
        except ValueError:
            diagnostics[name] = "Проверьте обязательные реквизиты и среду платежной системы."
    return diagnostics


def payment_methods():
    methods = {name: error is None for name, error in payment_diagnostics().items()}
    from shop_bot.port.context import current

    if not current():
        methods["telegram_stars"] = False
    return methods


def provider_context(provider):
    return load(PROVIDERS[provider].Config).context()


def check_context(order):
    context = provider_context(order["provider"])
    if order["provider_context"] and order["provider_context"] != context:
        raise PaymentError(
            "Provider account or environment changed; reconcile the original checkout"
        )
    # Previous releases created only mainnet CryptoBot invoices.
    if not order["provider_context"] and order["provider"] == "cryptobot":
        config = load(PROVIDERS[order["provider"]].Config)
        if config.cryptobot_environment != "mainnet":
            raise PaymentError("Legacy invoice belongs to mainnet")
    return context


async def checkout(user_id, state_data, provider):
    if not payment_methods().get(provider):
        raise ServiceError("Способ оплаты временно недоступен.")
    order = await run_sync(
        orders.create_order,
        user_id,
        state_data.get("plan_id"),
        state_data.get("action"),
        state_data.get("key_id", 0),
        provider,
        state_data.get("customer_email"),
        state_data.get("checkout_key"),
        provider_context(provider),
    )
    try:
        check_context(order)
    except PaymentError:
        raise ServiceError("Платёж требует сверки. Обратитесь в поддержку.") from None
    if order["review_required"] or order["status"] in (
        "canceled",
        "expired",
        "payment_failed",
        "invoice_failed",
        "manual_review",
        "reconciliation_required",
    ):
        raise ServiceError("Платёж недоступен. Обратитесь в поддержку.")
    if order["invoice_url"]:
        return Invoice(order["provider_id"], order["invoice_url"])
    if not await run_sync(commerce.claim_invoice, order["id"]):
        raise ServiceError("Платёж уже обрабатывается. Обратитесь в поддержку.")
    try:
        invoice = await PROVIDERS[provider].create_invoice(order)
        await run_sync(commerce.attach_invoice, order["id"], invoice)
        await run_sync(commerce.set_payment_state, order["id"], "pending")
        return invoice
    except Exception as exc:
        state = "invoice_failed" if isinstance(exc, PaymentRejected) else "invoice_unknown"
        await run_sync(commerce.set_payment_state, order["id"], state, type(exc).__name__)
        log.warning(
            "operation=checkout provider=%s payment_id=%s state=%s error_type=%s",
            provider,
            order["id"],
            state,
            type(exc).__name__,
        )
        raise ServiceError("Не удалось создать ссылку на оплату. Попробуйте позже.") from None


async def accept_webhook(provider, data, raw=b"", signature="", *, headers=None):
    if provider not in PROVIDERS:
        raise PaymentError("Unknown provider")
    auth = {key.lower(): value for key, value in (headers or {}).items()}
    if isinstance(signature, dict):
        auth.update({key.lower(): value for key, value in signature.items()})
    elif signature:
        auth["crypto-pay-api-signature"] = signature
    from shop_bot.port.context import current

    if runtime := current():
        if not runtime.commerce:
            raise PaymentError("Customer payment configuration is incomplete")
        await run_sync(runtime.payments.webhook, provider, data, raw, auth)
        return
    try:
        event = PROVIDERS[provider].webhook(data, raw, auth)
        if event is None:
            return
        # Check an existing order/account before permitting early invoice binding.
        order_id = event.order_id or await run_sync(
            commerce.order_by_external_id, provider, event.external_id
        )
        order = await run_sync(commerce.get_order, order_id)
        context = check_context(order)
        await run_sync(payment_events.apply, provider, event, context)
    except (ValueError, TypeError, KeyError) as exc:
        raise PaymentError("Invalid provider notification") from exc
