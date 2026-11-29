"""The reminder's renew button opens renewal in the bot (ported from shipap 00705c1)."""

import asyncio

from port_reference.test_dispatcher import callback_update, setup


def test_reminder_renew_button_opens_renewal_of_that_subscription_for_the_clicker():
    async def run():
        app, service, session = setup()
        sid = service.subscriptions[0]["id"]
        await app.dispatcher.feed_update(app.bot, callback_update("notice:renew:" + sid))
        screen = session.calls[-1].text
        assert "Выберите период" in screen and "Стандартный" in screen
        item = app.callback_action("notice:renew:" + sid, "202")
        assert item.owner == "202" and item.action == "periods"
        assert item.data == {"sid": sid, "intent": "renew"} and "account_id" not in item.data
        for bad in (
            "notice:renew:",
            "notice:renew:a b",
            "notice:renew:x:y",
            "notice:renew:" + "a" * 51,
            "notice:renew:abc\n",
        ):
            assert app.callback_action(bad, "202") is None

    asyncio.run(run())


# Regression guard: passes on the old code too, where the token was not recognised at all.
def test_renew_button_of_someone_elses_subscription_opens_nothing():
    async def run():
        app, service, session = setup()
        await app.dispatcher.feed_update(
            app.bot, callback_update("notice:renew:foreign-subscription")
        )
        texts = [getattr(call, "text", "") or "" for call in session.calls]
        assert not any("Выберите период" in text for text in texts)

    asyncio.run(run())
