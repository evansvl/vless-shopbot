"""Row 3.8, commit 4a: customers of the standalone bot through the core `ShopApp` on Postgres.

Rules of the old bot's tests: the username comes from the sender of the update only
(test_service_v9), `/start ref_<code>` binds the referrer (test_polished_flow), fresh private
activity lifts a Telegram block of notifications and a failed lift shows no error
(test_shipap_telegram_delivery_bot), consent is recorded with its source and the subscription
stays reachable while new documents wait (test_shared_backend), a tariff hidden from the bot
is not sold (test_v6).
"""

from __future__ import annotations

from datetime import timedelta
from itertools import count

import pytest
from aiogram import Bot
from aiogram.fsm.storage.memory import MemoryStorage
from core.test_app import FakeSession
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from shop_bot.standalone.compose import compose
from shop_bot.standalone.store.customers import StandaloneCustomers
from vless_shopbot_core.bot import default_screens, start
from vless_shopbot_core.errors import TemporaryFailure
from vless_shopbot_infrastructure.db import (
    Account,
    LegalConsent,
    Product,
    Setting,
    take_subscription_seq,
)
from vless_shopbot_infrastructure.db import Subscription as SubscriptionRow

DATE = 1791384304
_ids = count(10_000)


def user(uid, username=None):
    found = {"id": uid, "is_bot": False, "first_name": "Пример"}
    if username:
        found["username"] = username
    return found


def message(text, uid=501, *, username=None, chat_id=None, chat_type="private"):
    return {
        "update_id": next(_ids),
        "message": {
            "message_id": next(_ids),
            "date": DATE,
            "chat": {"id": uid if chat_id is None else chat_id, "type": chat_type},
            "from": user(uid, username),
            "text": text,
        },
    }


def press(data, uid=501, *, author=None):
    """A callback of `uid`; the pressed message may name another `author` (a bot, a forward)."""
    shown = {"message_id": 7, "date": DATE, "chat": {"id": uid, "type": "private"}, "text": "меню"}
    if author is not None:
        shown["from"] = author
    return {
        "update_id": next(_ids),
        "callback_query": {
            "id": f"cb{next(_ids)}",
            "from": user(uid),
            "chat_instance": "ci",
            "data": data,
            "message": shown,
        },
    }


class Bench:
    def __init__(self, harness, scope, screens):
        self.scope = scope
        self.shop = harness.shop(scope)
        self.db = self.shop.db
        self.app = compose(self.shop.ctx, storage=MemoryStorage(), screens=screens)
        self.session = FakeSession()
        self.bot = Bot(f"{scope.tg_bot_id}:example-token", session=self.session)

    async def feed(self, update):
        return await self.app.feed(self.bot, update)

    def account(self, uid=501) -> Account:
        with self.db.transaction() as session:
            found = session.scalar(select(Account).where(Account.telegram_id == uid))
            assert found is not None
            session.expunge(found)
            return found


async def bench(standalone_harness, screens=None):
    scope = await standalone_harness.new_shop()
    return Bench(standalone_harness, scope, screens or [start.register])


# Username (old test_service_v9)


async def test_the_username_comes_from_the_sender_of_the_update(standalone_harness):
    b = await bench(standalone_harness)
    await b.feed(message("/start", username="synthetic_owner"))
    assert b.account().telegram_username == "synthetic_owner"
    # The pressed message is from someone else with a username: only the presser counts.
    stranger = {"id": 777, "is_bot": True, "first_name": "Бот", "username": "example_vpn_bot"}
    await b.feed(press("m:unknown", author=stranger))
    assert b.account().telegram_username is None
    await b.feed(message("/start", username="bad name!"))  # not a Telegram username
    assert b.account().telegram_username is None
    await b.app.close()


# Referral /start (old test_polished_flow)


async def test_start_with_a_referral_code_binds_the_referrer_once(standalone_harness):
    b = await bench(standalone_harness)
    await b.feed(message("/start", uid=501))
    referrer = b.account(501)
    await b.feed(message(f"/start ref_{referrer.id}", uid=502))
    await b.feed(message(f"/start@example_vpn_bot ref_{referrer.id}", uid=503))
    assert b.account(502).referrer_id == referrer.id
    assert b.account(503).referrer_id == referrer.id
    # Only the first update binds: a later link of someone else changes nothing.
    await b.feed(message("/start", uid=504))
    await b.feed(message(f"/start ref_{b.account(504).id}", uid=502))
    assert b.account(502).referrer_id == referrer.id
    await b.app.close()


# Telegram block of notifications (old test_shipap_telegram_delivery_bot)


def block(b, uid=501):
    with b.db.transaction() as session:
        account = session.scalar(select(Account).where(Account.telegram_id == uid))
        account.telegram_notifications_blocked = True
        return account.id


def activity(b, account_id):
    with b.db.transaction() as session:
        row = session.get(Setting, f"telegram-activity:{account_id}")
        return None if row is None else row.value.get("generation")


@pytest.mark.parametrize("inbound", ["message", "callback", "foreign_chat", "group"])
async def test_only_fresh_private_activity_lifts_the_telegram_block(standalone_harness, inbound):
    b = await bench(standalone_harness)
    await b.feed(message("/start"))
    account_id = block(b)
    update = {
        "message": message("/start"),
        "callback": press("m:unknown"),
        "foreign_chat": message("/start", chat_id=502),
        "group": message("/start", chat_id=-100500, chat_type="group"),
    }[inbound]
    await b.feed(update)
    lifted = inbound in {"message", "callback"}
    assert b.account().telegram_notifications_blocked is not lifted
    assert (activity(b, account_id) is not None) is lifted
    await b.app.close()


@pytest.mark.parametrize("inbound", ["message", "callback"])
async def test_a_failed_lift_shows_no_error_and_the_repeat_lifts_it(
    standalone_harness, monkeypatch, inbound
):
    b = await bench(standalone_harness)
    await b.feed(message("/start"))
    block(b)
    b.session.calls.clear()

    def broken(session, account):
        raise OperationalError("UPDATE", {}, Exception("synthetic resume failure 501"))

    monkeypatch.setattr(StandaloneCustomers, "_resume_notifications_in", staticmethod(broken))
    update = message("/start") if inbound == "message" else press("m:unknown")
    with pytest.raises(TemporaryFailure):  # the webhook answers 500: Telegram repeats it
        await b.feed(update)
    assert b.session.calls == []  # no error screen
    assert b.account().telegram_notifications_blocked is True
    monkeypatch.undo()
    await b.feed(update)
    assert b.account().telegram_notifications_blocked is False
    [screen] = b.session.sent()
    assert "Действие не выполнено" not in screen.text
    await b.app.close()


# Consent record and re-consent (old test_shared_backend v6)


async def test_consent_is_recorded_from_telegram_and_new_documents_keep_the_subscription(
    standalone_harness,
):
    b = await bench(standalone_harness, default_screens())
    await b.feed(message("/start", uid=601))
    consent = b.session.sent()[-1]
    labels = [btn.text for row in consent.reply_markup.inline_keyboard for btn in row]
    assert len(labels) == 3 and labels[-1].endswith("Принимаю условия")
    accept = consent.reply_markup.inline_keyboard[-1][0]
    assert accept.style == "success"
    await b.feed(press(accept.callback_data, uid=601))
    assert "Меню" in b.session.sent()[-1].text
    account = b.account(601)
    with b.db.transaction() as session:
        documents = {
            d["document_type"]: d for d in session.get(Setting, "legal").value["documents"]
        }
        rows = session.scalars(
            select(LegalConsent).where(LegalConsent.account_id == account.id)
        ).all()
        assert sorted(row.document_type for row in rows) == ["offer", "privacy"]
        for row in rows:
            assert (row.source, row.context) == ("telegram", "first_use")
            assert row.document_version == documents[row.document_type]["version"]
            assert row.document_url == documents[row.document_type]["url"]
        values = dict(
            id="9007199254740991",
            account_id=account.id,
            product_id=session.scalars(select(Product.id)).first(),
            name="Моя подписка",
            status="active",
            expires_at=b.shop.ctx.clock.now() + timedelta(days=30),
            connection_url="https://vpn.example.test/sub/synthetic",
        )
        if hasattr(SubscriptionRow, "seq"):
            values["seq"] = take_subscription_seq(session, account.id)
        session.add(SubscriptionRow(**values))
        # The owner moves the documents to new addresses: a new edition to accept.
        legal = session.get(Setting, "legal")
        moved = [{**d, "url": d["url"] + "?revision=2"} for d in legal.value["documents"]]
        legal.value = {**legal.value, "documents": moved}
    await b.feed(message("/start", uid=601))
    again = b.session.sent()[-1]
    assert again.reply_markup.inline_keyboard[-1][0].text.endswith("Принимаю условия")
    assert any(
        "?revision=2" in (btn.url or "")
        for row in again.reply_markup.inline_keyboard
        for btn in row
    )
    # While the new documents wait, the subscription stays the customer's and opens.
    await b.feed(press("a:subscriptions", uid=601))
    shown = b.session.sent()[-1]
    assert "Действие не выполнено" not in shown.text
    # The only subscription opens as its card, with «Подключить подписку».
    assert "Состояние: Действует" in shown.text
    labels = [btn.text for row in shown.reply_markup.inline_keyboard for btn in row]
    assert "🔌 Подключить подписку" in labels
    ports = standalone_harness.backends(b.scope)
    [sub] = await ports.subscriptions.list(b.scope, str(account.id))
    assert sub.id == "9007199254740991"
    await b.app.close()


# A tariff hidden from the bot (old test_v6 admin catalog)


async def test_a_tariff_hidden_from_the_bot_is_not_offered(standalone_harness):
    b = await bench(standalone_harness)
    await b.feed(message("/start"))
    customer = str(b.account().id)
    ports = standalone_harness.backends(b.scope)
    shown = [t.id for t in await ports.catalog.tariffs(b.scope, customer, "new", None)]
    assert len(shown) >= 2
    with b.db.transaction() as session:
        product = session.get(Product, shown[0])
        product.presentation = {**(product.presentation or {}), "visible_bot": False}
    after = [t.id for t in await ports.catalog.tariffs(b.scope, customer, "new", None)]
    assert after == shown[1:]
    await b.app.close()
