"""Real process death across external invoice and durable paid-state boundaries."""

import asyncio
import json
import subprocess
import sys

import pytest
from helpers import signed_payment

from shop_bot.core.exceptions import ServiceError
from shop_bot.db import commerce
from shop_bot.db.session import connect
from shop_bot.services import orders, payments, subscriptions

SCRIPT = r"""
import asyncio,json,os,sys
from shop_bot.db import commerce,payment_events
from shop_bot.integrations.payments import PROVIDERS
from shop_bot.integrations.payments.common import Invoice
from shop_bot.services import payments
provider,phase,marker,state,callback=sys.argv[1:]
async def create(order):
    with open(marker,'a') as output:
        output.write('accepted\n'); output.flush(); os.fsync(output.fileno())
    return Invoice('42','https://pay.example/42')
PROVIDERS[provider].create_invoice=create
original=commerce.attach_invoice
def attach(*args):
    if phase=='before_invoice_commit': os._exit(77)
    result=original(*args)
    if phase=='after_invoice_commit': os._exit(77)
    return result
commerce.attach_invoice=attach
original_apply=payment_events.apply
def apply(*args):
    result=original_apply(*args)
    os._exit(77)
payment_events.apply=apply
async def run():
    await payments.checkout(100,json.loads(state),provider)
    data,raw,auth=json.loads(callback)
    await payments.accept_webhook(provider,data,raw.encode(),auth)
asyncio.run(run())
raise AssertionError('crash boundary not reached')
"""


@pytest.mark.parametrize(
    "phase", ["before_invoice_commit", "after_invoice_commit", "after_paid_commit"]
)
async def test_invoice_and_webhook_crash_boundaries(
    customer, remote, payment_provider, phase, tmp_path
):
    provider = payment_provider
    state = dict(plan_id=1, action="new", key_id=0, checkout_key="persistent-checkout")
    order = orders.create_order(
        customer,
        1,
        "new",
        0,
        provider,
        checkout_key=state["checkout_key"],
        provider_context=payments.provider_context(provider),
    )
    data, raw, auth = signed_payment(provider, order["id"])
    marker = tmp_path / "externally-created.txt"
    child = await asyncio.to_thread(
        subprocess.run,
        [
            sys.executable,
            "-c",
            SCRIPT,
            provider,
            phase,
            str(marker),
            json.dumps(state),
            json.dumps([data, raw.decode(), auth]),
        ],
        capture_output=True,
        timeout=30,
    )
    assert child.returncode == 77, child.stderr.decode(errors="replace")
    assert marker.read_text() == "accepted\n"
    if phase == "before_invoice_commit":
        with pytest.raises(ServiceError):
            await payments.checkout(customer, state, provider)
    else:
        assert (await payments.checkout(customer, state, provider)).url == "https://pay.example/42"
    for _ in range(3):
        await payments.accept_webhook(provider, data, raw, auth)
        await subscriptions.recover_payments()
    assert commerce.get_order(order["id"])["status"] == "fulfilled"
    assert len(remote.users) == 1
    with connect() as conn:
        assert conn.execute("SELECT count(*) FROM transactions").fetchone()[0] == 1
        assert (
            conn.execute("SELECT count(*) FROM notifications WHERE status='pending'").fetchone()[0]
            == 1
        )
        assert (
            conn.execute("SELECT count(*) FROM payment_events WHERE status='paid'").fetchone()[0]
            == 1
        )
