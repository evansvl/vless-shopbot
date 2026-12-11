"""Read-only provider reconciliation; never repeats ambiguous create requests."""

import asyncio
import logging
from dataclasses import replace

from shop_bot.core.asyncio import run_sync
from shop_bot.db import commerce, payment_events, payment_recovery
from shop_bot.integrations.payments import PROVIDERS
from shop_bot.services.payments import check_context

log = logging.getLogger(__name__)


async def recover_invoices():
    semaphores = {provider: asyncio.Semaphore(2) for provider in PROVIDERS}

    async def recover(order_id):
        order = await run_sync(commerce.get_order, order_id)
        provider = order["provider"]
        async with semaphores[provider]:
            if not await run_sync(payment_recovery.claim, order_id):
                return
            order = await run_sync(commerce.get_order, order_id)
            provider = order["provider"]
            try:
                context = check_context(order)
                # Only Heleket documents a lookup by merchant order identity.
                if not order["provider_id"] and provider != "heleket":
                    await run_sync(
                        payment_recovery.failed, order_id, "MissingExternalIdentity", terminal=True
                    )
                    return
                event, invoice = await PROVIDERS[provider].get_payment(order)
                if event.order_id and event.order_id != order_id:
                    raise ValueError("Unexpected provider order identity")
                if order["provider_id"] and order["provider_id"] != event.external_id:
                    raise ValueError("Unexpected provider invoice identity")
                # Always correlate to the selected checkout, even if the API omits payload.
                event = replace(event, order_id=order_id)
                await run_sync(payment_events.apply, provider, event, context)
                if invoice:
                    await run_sync(commerce.attach_invoice, order_id, invoice)
                    await run_sync(commerce.set_payment_state, order_id, "pending")
            except Exception as exc:
                await run_sync(payment_recovery.failed, order_id, type(exc).__name__)
                log.warning(
                    "operation=payment_recovery provider=%s payment_id=%s error_type=%s",
                    provider,
                    order_id,
                    type(exc).__name__,
                )

    await asyncio.gather(
        *(recover(order_id) for order_id in await run_sync(payment_recovery.ready, PROVIDERS))
    )
