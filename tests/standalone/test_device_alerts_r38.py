"""The owner's «Устройство отвязано» alerts (`DeviceAlerts`): rules the old bot's tests held (row 3.8).

A real runtime on Postgres, the jobs as `DeviceModeration.complete` queues them (with the raw
`hwid`), and a fake sender. From `test_owner_alert_delivery.py` and `test_service_v9.py` of the
old bot: the text names the device and the warning threshold but never the hardware id or a
connection link; an alert whose acknowledgement failed after the send is never sent again; a
send that timed out leaves the outcome for review.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage

from shop_bot.standalone.telegram_admin.alerts import DeviceAlerts

OWNER_TG = 101
HWID = "EXAMPLE-OWNER-HWID-0001"
LINK = "https://vpn.example.test/must-not-render"


class Sender:
    """Records `send_message`; raises the queued errors first, one per call."""

    def __init__(self):
        self.sent, self.errors = [], []

    async def send_message(self, chat_id, text, **kwargs):
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append((chat_id, text, kwargs))


def queue_alert(runtime):
    """An `owner_device_unlink` job with every field `DeviceModeration.complete` stores."""
    from vless_shopbot_infrastructure.db import Account, Job, now

    with runtime.db.transaction() as session:
        if session.query(Account).filter_by(telegram_id=OWNER_TG).one_or_none() is None:
            session.add(Account(telegram_id=OWNER_TG))
        customer = Account(telegram_id=777_200 + len(session.query(Account).all()))
        customer.telegram_username = "example_customer"
        session.add(customer)
        session.flush()
        event = str(uuid4())
        job = Job(
            id=str(uuid4()),
            key="owner-device-unlink:" + event,
            kind="owner_device_unlink",
            account_id=customer.id,
            payload={
                "target_id": str(OWNER_TG),
                "account_id": str(customer.id),
                "telegram_id": str(customer.telegram_id),
                "telegram_username": "example_customer",
                "email": None,
                "subscription_id": str(uuid4()),
                "device_id": str(uuid4()),
                "device_name": "Пример телефона",
                "hwid": HWID,
                "connection_url": LINK,
                "generation": 1,
                "unlink_mode": "single",
                "unlink_event_id": event,
                "month": "2026-10",
                "unlink_month": 2,
                "unlink_total": 7,
                "unlink_individual_month": 2,
                "unlink_individual_total": 6,
                "unlink_bulk_month": 0,
                "unlink_bulk_total": 1,
                "current_warnings": 1,
                "total_warnings": 4,
                "unlink_blocked": False,
                "actions": ["warn", "block"],
            },
            state="pending",
            attempts=0,
            available_at=now(),
        )
        session.add(job)
        session.flush()
        return job.id


def job_state(runtime, job_id):
    from vless_shopbot_infrastructure.db import Job

    with runtime.db.transaction() as session:
        return session.get(Job, job_id).state


def alerts_for(runtime, bot):
    return DeviceAlerts(runtime.console, runtime.commerce, bot, runtime.settings.owner_id)


async def test_an_alert_names_the_device_and_threshold_but_never_the_hwid_or_a_link(
    running_installation,
):
    """`test_owner_success_notice_shows_device_identity_and_warning_threshold_without_credentials`
    and `test_owner_alert_acknowledges_after_delivery_without_raw_hardware_or_credentials`."""
    runtime = running_installation
    job_id = queue_alert(runtime)
    bot = Sender()

    assert await alerts_for(runtime, bot).deliver() == 1
    [(chat_id, text, _)] = bot.sent
    assert chat_id == OWNER_TG
    assert "@example_customer" in text and "Устройство: Пример телефона" in text
    assert "Предупреждения: 1/2 · всего: 4" in text
    assert "Отвязки за 2026-10 · МСК: 2" in text
    assert "По одному · за месяц: 2 · всего: 6" in text
    assert "Все устройства · за месяц: 0 · всего: 1" in text
    assert HWID not in text and "HWID" not in text.upper()
    assert "must-not-render" not in text and "https://" not in text
    assert job_state(runtime, job_id) == "done"  # acknowledged after the send


async def test_an_alert_whose_acknowledgement_failed_is_never_sent_again(
    running_installation, monkeypatch
):
    """`test_send_then_ack_crash_does_not_resend_on_next_tick`."""
    runtime = running_installation
    job_id = queue_alert(runtime)
    bot = Sender()

    def crash(*args, **kwargs):
        raise RuntimeError("example persistence failure")

    monkeypatch.setattr(runtime.console, "acknowledge_owner_alert", crash)
    with pytest.raises(RuntimeError):
        await alerts_for(runtime, bot).deliver()
    assert len(bot.sent) == 1
    assert job_state(runtime, job_id) == "in_flight"
    assert await alerts_for(runtime, bot).deliver() == 0
    assert len(bot.sent) == 1 and job_state(runtime, job_id) == "in_flight"


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        TelegramNetworkError(SendMessage(chat_id=OWNER_TG, text="x"), "Request timeout error"),
    ],
    ids=["timeout", "aiogram-timeout"],
)
async def test_a_send_that_timed_out_leaves_the_alert_for_review(running_installation, error):
    """`test_transport_failure_persists_owner_delivery_outcome[timeout]`: the outcome is
    unknown, so the alert goes to review and is not sent again."""
    runtime = running_installation
    job_id = queue_alert(runtime)
    bot = Sender()
    bot.errors.append(error)

    assert await alerts_for(runtime, bot).deliver() == 0
    assert job_state(runtime, job_id) == "review"
    assert await alerts_for(runtime, bot).deliver() == 0
    assert bot.sent == [] and job_state(runtime, job_id) == "review"
