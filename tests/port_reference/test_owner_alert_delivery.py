"""Owner "device unlinked" alerts: delivery outcome on transport failure, no resend, safe message text.

(ported from shipap tests/bot/test_owner_alert_delivery.py at cbcea3b)

Adapted: the source runs against the shipap integration fixture `bot_admin_v7`
(tests/integration/test_bot_admin_v7.py: a real PostgreSQL database with an owner, a customer and a
`Job(kind="owner_device_unlink")`), which is not part of our tree. The scenarios are kept against
`FakeOwnerConsole`, a private in-memory stand-in for the four console methods the adapter calls
(`pending_owner_alerts`, `claim_owner_alert`, `fail_owner_alert`, `acknowledge_owner_alert`). It follows
the job state machine of src/sunrise_infrastructure/bot_admin.py: claim moves pending to in_flight with a
5-minute lease (so a crashed in_flight job is not listed again on the next tick), a failure is recorded
only for an in_flight job, a rate limit returns it to pending with a future retry time, acknowledge marks
it done. What is lost is the check that these states are persisted in the database; what is kept is that
`BotApplication.deliver_owner_alerts` reports the right outcome for each failure, never resends after an
unacknowledged send, and renders the alert without hwid or connection URL.
"""

import asyncio
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.methods import SendMessage
from shop_bot.standalone.safety import BotSafety

from .test_dispatcher import setup

OWNER_UID = "700042"
OWNER_ACCOUNT = "9223372036854775700"
CUSTOMER_ACCOUNT = "9223372036854775701"


class FakeOwnerConsole:
    """In-memory owner-alert queue with the state transitions of BotConsole (no database)."""

    def __init__(self, owner_id):
        self.settings = SimpleNamespace(owner_id=owner_id)
        self.jobs = {}

    def add(self, job_id, payload):
        self.jobs[job_id] = {"state": "pending", "leased": False, "attempts": 0, "payload": payload}

    def _authorize(self, actor):
        assert str(actor) == OWNER_ACCOUNT

    def pending_owner_alerts(self, actor, limit=10):
        self._authorize(actor)
        owner = str(self.settings.owner_id)
        return {
            "items": [
                {"id": job_id, "target_id": owner, "payload": job["payload"]}
                for job_id, job in self.jobs.items()
                if job["state"] == "pending" and not job["leased"] and job["payload"]["target_id"] == owner
            ][:limit]
        }

    def claim_owner_alert(self, actor, job_id):
        self._authorize(actor)
        job = self.jobs[job_id]
        if job["state"] != "pending" or job["leased"]:
            return None
        # Real console: state in_flight, attempts + 1, available_at = now + 5 minutes.
        job.update(state="in_flight", leased=True, attempts=job["attempts"] + 1)
        return {"id": job_id, "target_id": str(self.settings.owner_id), "payload": job["payload"]}

    def fail_owner_alert(self, actor, job_id, *, state="review", retry_after=None):
        self._authorize(actor)
        assert state in {"review", "blocked", "pending"}
        if state == "pending":
            assert type(retry_after) is int and 1 <= retry_after <= 3600
        job = self.jobs[job_id]
        if job["state"] != "in_flight":
            return {"id": job_id, "state": job["state"]}
        if state == "pending":
            # available_at = now + retry_after: not listed again on an immediate next tick.
            state = "pending" if job["attempts"] <= 3 else "review"
        job["state"] = state
        return {"id": job_id, "state": state}

    def acknowledge_owner_alert(self, actor, job_id):
        self._authorize(actor)
        job = self.jobs[job_id]
        assert job["state"] in {"in_flight", "done"}
        job["state"] = "done"
        return {"id": job_id, "state": "done"}


def application():
    app, commerce, transport = setup()
    console = FakeOwnerConsole(OWNER_UID)
    app.accounts = SimpleNamespace(settings=console.settings)
    app.admin_console = console
    uid = console.settings.owner_id
    app.safety = BotSafety(frozenset({"700001"}), frozenset({uid}))
    app.bot.session.safety = app.safety
    identifier = "bot-claim:synthetic"
    console.add(
        identifier,
        {
            "target_id": uid,
            "account_id": CUSTOMER_ACCOUNT,
            "month": "2026-10",
            "unlink_month": 2,
            "unlink_total": 7,
            "connection_url": "must-not-render",
            "hwid": "SYNTHETIC-OWNER-DEVICE",
            "device_id": "synthetic-device",
            "device_name": "Синтетическое устройство",
            "generation": 1,
            "telegram_username": "synthetic_customer",
        },
    )
    dto = {"id": OWNER_ACCOUNT, "telegram_id": uid, "email": None, "email_verified": True}
    commerce.resolve_telegram = lambda *args, **kwargs: dto
    commerce.account_info = lambda *args: dto
    return app, console, identifier, transport


@pytest.mark.parametrize("failure", ["timeout", "forbidden", "429"])
def test_transport_failure_persists_owner_delivery_outcome(failure):
    async def run():
        app, console, identifier, _ = application()
        method = SendMessage(chat_id=console.settings.owner_id, text="Синтетическое сообщение")
        error = {
            "timeout": TimeoutError(),
            "forbidden": TelegramForbiddenError(method, "Forbidden"),
            "429": TelegramRetryAfter(method, "Retry", 5),
        }[failure]

        async def send(*args, **kwargs):
            assert console.jobs[identifier]["state"] == "in_flight"
            raise error

        app.presenter.show = send
        with pytest.raises(type(error)):
            await app.deliver_owner_alerts()
        assert (
            console.jobs[identifier]["state"]
            == {"timeout": "review", "forbidden": "blocked", "429": "pending"}[failure]
        )
        assert await app.deliver_owner_alerts() == 0

    asyncio.run(run())


def test_send_then_ack_crash_does_not_resend_on_next_tick(monkeypatch):
    async def run():
        app, console, identifier, transport = application()

        def crash(*args):
            raise RuntimeError("synthetic persistence failure")

        monkeypatch.setattr(console, "acknowledge_owner_alert", crash)
        with pytest.raises(RuntimeError):
            await app.deliver_owner_alerts()
        assert len(transport.calls) == 1
        assert "must-not-render" not in transport.calls[0].text
        assert await app.deliver_owner_alerts() == 0
        assert len(transport.calls) == 1
        assert console.jobs[identifier]["state"] == "in_flight"

    asyncio.run(run())


def test_owner_success_notice_shows_device_identity_and_warning_threshold_without_credentials():
    async def run():
        app, _, _, transport = application()
        assert await app.deliver_owner_alerts() == 1
        message = transport.calls[-1].text
        assert "SYNTHETIC-OWNER-DEVICE" not in message
        assert "@synthetic_customer" in message
        assert "Синтетическое устройство" in message
        assert "Предупреждения: 0/2" in message
        assert "must-not-render" not in message

    asyncio.run(run())
