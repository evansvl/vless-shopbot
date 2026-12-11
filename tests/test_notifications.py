from types import SimpleNamespace

import pytest

from shop_bot.bot.notifications import deliver_pending
from shop_bot.db import commerce
from shop_bot.db.notifications import pending
from shop_bot.services import orders, subscriptions
from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.notifications import NotificationService


def test_event_delivery_audiences_require_current_staff_allowlist():
    service = NotificationService.__new__(NotificationService)
    service.db = None
    service.settings = SimpleNamespace(
        current_admin_ids=lambda: ("101", "102"), owner_id="101", admin_telegram_allowlist=()
    )

    class Session:
        def get(self, model, identifier):
            return None

    assert service._audiences_in(Session(), SimpleNamespace(id=1, telegram_id=101)) == {
        "account",
        "staff",
        "owner",
    }
    assert service._audiences_in(Session(), SimpleNamespace(id=2, telegram_id=102)) == {
        "account",
        "staff",
    }
    assert service._audiences_in(Session(), SimpleNamespace(id=3, telegram_id=103)) == {"account"}


def test_removed_browser_push_capability_is_fail_closed_for_legacy_policy():
    from shop_bot.port.settings import ApplicationPolicy

    policy = ApplicationPolicy(
        SimpleNamespace(
            application_instance="shop",
            bot_token="123:token",
            panel_base_url="https://panel.example",
            payment_checkout_hosts={},
            smtp_host=None,
        ),
        database=None,
    )
    with pytest.raises(DomainError, match="временно недоступна"):
        policy.require("push_delivery")


async def test_delivery_failure_does_not_undo_or_repeat_payment(customer, remote):
    order = orders.create_order(customer, 1, "new", 0, "cryptobot")
    commerce.attach_provider(order["id"], "external")
    commerce.confirm_payment(order["id"], "cryptobot", "external", 10000, "RUB")
    await subscriptions.fulfill(order["id"])

    class Bot:
        id = 123456
        fail = True
        sends = 0

        async def send_message(self, *args, **kwargs):
            if self.fail:
                raise RuntimeError("Telegram unavailable")
            self.sends += 1

    bot = Bot()
    await deliver_pending(bot)
    assert not pending()
    assert commerce.get_order(order["id"])["status"] == "fulfilled"
    bot.fail = False
    await deliver_pending(bot)
    await deliver_pending(bot)
    assert bot.sends == 0
    assert not pending()
