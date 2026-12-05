"""`vless_shopbot_core.jobs.run_job` on the memory backend (row 3.5 review R3, spec 4.5)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from vless_shopbot_core.errors import TemporaryFailure
from vless_shopbot_core.jobs import UnconfirmedStarsPayment, run_job
from vless_shopbot_core.models import JobRequest
from vless_shopbot_core.testing.contracts._support import (
    customer,
    fact,
    new_quote,
    open_payment,
)
from vless_shopbot_core.testing.fakes import MemoryHarness, MemoryPlatform


@pytest.fixture
async def stars():
    h = MemoryHarness(MemoryPlatform())
    s = await h.new_shop()
    b = h.backends(s)
    c = await customer(h, s)
    payment = await open_payment(b, s, c, await new_quote(b, s, c.id, method="stars"), "stars")
    return h, s, b, c, payment


def scan(b, payment, payer, kind="stars_scan"):
    return JobRequest(kind=kind, payment_id=payment.id, run_at=b.clock.now(), payer=payer)


def alerts(sent):
    return [item for item in sent if item.to == "owner"]


async def test_a_scan_of_a_paid_order_is_done_quietly(stars):
    h, s, b, c, payment = stars
    await b.payments.settle(s, payment.id, fact(payment, b.clock.now()))
    await run_job(b, s, scan(b, payment, c.tg_user_id))
    assert alerts(await h.sent(s)) == []


async def test_a_scan_of_an_order_still_pending_waits_for_its_end(stars):
    h, s, b, c, payment = stars
    with pytest.raises(TemporaryFailure):
        await run_job(b, s, scan(b, payment, c.tg_user_id))
    assert alerts(await h.sent(s)) == []


async def test_an_order_ok_at_pre_checkout_but_never_paid_alerts_the_owner(stars):
    """Telegram got ok and the invoice ran out with no `successful_payment` recorded."""
    h, s, b, c, payment = stars
    await h.advance(payment.expires_at - b.clock.now())
    with pytest.raises(UnconfirmedStarsPayment):
        await run_job(b, s, scan(b, payment, c.tg_user_id))
    [alert] = alerts(await h.sent(s))
    assert payment.id in alert.request_key


@pytest.mark.parametrize("kind", ["stars_scan", "stars_refund"])
async def test_a_stars_job_without_what_it_needs_is_an_alerted_failure(stars, kind):
    """A refund without its fact, a scan without its payer: never a silent done."""
    h, s, b, c, payment = stars
    job = scan(b, payment, None, kind=kind)
    with pytest.raises(UnconfirmedStarsPayment):
        await run_job(b, s, job)
    assert len(alerts(await h.sent(s))) == 1
    with pytest.raises(UnconfirmedStarsPayment):
        await run_job(b, s, replace(job, run_at=job.run_at + timedelta(minutes=1)))
    assert len(alerts(await h.sent(s))) == 1, "one alert per job kind and payment"


async def test_a_cancelled_order_ok_at_pre_checkout_alerts_once_its_invoice_ends(stars):
    """Spec 4.5: a charge can still land on a cancelled payment, so cancelled is not settled."""
    h, s, b, c, payment = stars
    await h.cancel_payment(s, payment.id)
    with pytest.raises(TemporaryFailure):
        await run_job(b, s, scan(b, payment, c.tg_user_id))
    assert alerts(await h.sent(s)) == []
    await h.advance(payment.expires_at - b.clock.now())
    with pytest.raises(UnconfirmedStarsPayment):
        await run_job(b, s, scan(b, payment, c.tg_user_id))
    [alert] = alerts(await h.sent(s))
    assert payment.id in alert.request_key
