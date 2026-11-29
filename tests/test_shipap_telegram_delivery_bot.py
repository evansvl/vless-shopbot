"""Fresh private activity in the bot clears a Telegram block (ported from shipap 4085a2b)."""

import asyncio

import pytest
from port_reference.test_dispatcher import callback_update, find_button, message_update, setup

AID = "9223372036854775700"


def private_update(inbound):
    update = message_update()
    if inbound == "foreign_chat":
        chat = update.message.chat.model_copy(update={"id": 102})
        return update.model_copy(
            update={"message": update.message.model_copy(update={"chat": chat})}
        )
    if inbound == "group":
        chat = update.message.chat.model_copy(update={"type": "group"})
        return update.model_copy(
            update={"message": update.message.model_copy(update={"chat": chat})}
        )
    return update


# "foreign_chat" and "group" are regression guards: older private-chat checks already stop
# them before any account work, so they pass without the resume fix too.
@pytest.mark.parametrize("inbound", ["message", "callback", "foreign_chat", "group"])
def test_only_fresh_private_owner_activity_resumes_telegram_delivery(inbound):
    async def run():
        app, service, session = setup()
        resumed = []
        service.resume_telegram_notifications = lambda aid, telegram_id: resumed.append(
            (aid, telegram_id)
        )
        if inbound == "callback":
            await app.dispatcher.feed_update(app.bot, message_update())
            resumed.clear()
            update = callback_update(find_button(session, "Подписки"))
        else:
            update = private_update(inbound)
        await app.dispatcher.feed_update(app.bot, update)
        assert resumed == ([(AID, 101)] if inbound in {"message", "callback"} else [])

    asyncio.run(run())


@pytest.mark.parametrize("inbound", ["message", "callback"])
def test_failed_resume_never_turns_an_update_into_an_error(inbound, caplog):
    async def run():
        app, service, session = setup()

        def broken(aid, telegram_id):
            raise RuntimeError("synthetic resume failure 101")

        if inbound == "callback":
            await app.dispatcher.feed_update(app.bot, message_update())
            service.resume_telegram_notifications = broken
            update = callback_update(find_button(session, "Подписки"))
        else:
            service.resume_telegram_notifications = broken
            update = message_update()
        sent = len(session.calls)
        await app.dispatcher.feed_update(app.bot, update)
        texts = [getattr(call, "text", "") or "" for call in session.calls[sent:]]
        assert texts and not any("Действие не выполнено" in text for text in texts)
        if inbound == "callback":
            assert "Мой &lt;VPN&gt;" in texts[-1]
        else:
            assert find_button(session, "Подписки")

    with caplog.at_level("WARNING", logger="sunrise_bot.adapter"):
        asyncio.run(run())
    record = next(r for r in caplog.records if "telegram_notifications_resume" in r.getMessage())
    assert "RuntimeError" in record.getMessage() and "101" not in record.getMessage()
