"""Compact server news feed on a synthetic transport, no DB or Telegram network (ported from shipap tests/bot/test_node_news_compact.py at cbcea3b).

Our build removed the server-news screen together with its `node_news:*` cache (docs/ai/NOTIFICATIONS.md,
migration shop_0022). The eight upstream tests check the feed's grouping, history pages, cursors, icons and
the subscription hint, none of which exist here, so they are dropped. One check is kept from
test_empty_feed_keeps_navigation_and_no_history_button, adapted to the removed route: an old "node_news"
callback still lands on a screen with navigation, never reads a feed and leaves no server actions.
"""

import asyncio

from .test_dispatcher import callback_update, find_button, setup


def test_removed_news_route_keeps_navigation_and_reads_no_feed():
    async def run():
        app, service, session = setup()
        reads = []
        service.node_news = lambda *args, **kwargs: reads.append((args, kwargs)) or {"items": []}
        token = app.button("101", "Новости серверов", "node_news").callback_data
        await app.dispatcher.feed_update(app.bot, callback_update(token))
        assert "Меню устарело" in session.calls[-1].text
        assert find_button(session, "Главное меню")
        assert reads == []
        assert not any(action.data.get("server") for action in app.actions.values())

    asyncio.run(run())
