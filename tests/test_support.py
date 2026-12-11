from datetime import UTC, datetime

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import Chat, ForumTopic, Message, Update, User
from test_bot import TelegramSession

from shop_bot.bot.support_handlers import get_support_router
from shop_bot.db.repositories import get_support_thread_id


class SupportSession(TelegramSession):
    async def make_request(self, bot, method, timeout=None):
        if method.__api_method__ == "createForumTopic":
            self.calls.append(method)
            return ForumTopic(message_thread_id=123, name=method.name, icon_color=0)
        return await super().make_request(bot, method, timeout)


async def test_support_ticket_and_replies_use_configured_group(customer):
    session = SupportSession()
    bot = Bot("123456:support-test-token", session=session)
    dp = Dispatcher(events_isolation=SimpleEventIsolation())
    dp.include_router(get_support_router(-100100))
    user = User(id=100, is_bot=False, first_name="<Customer>")
    start = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=100, type="private"),
        from_user=user,
        text="/start",
    )
    try:
        await dp.feed_update(bot, Update(update_id=1, message=start))
        assert get_support_thread_id(customer) == 123
        await dp.feed_update(
            bot, Update(update_id=2, message=start.model_copy(update={"text": "Help"}))
        )
        reply = Message(
            message_id=2,
            date=datetime.now(UTC),
            chat=Chat(id=-100100, type="supergroup"),
            from_user=User(id=200, is_bot=False, first_name="Admin"),
            message_thread_id=123,
            is_topic_message=True,
            text="Reply",
        )
        await dp.feed_update(bot, Update(update_id=3, message=reply))
        copies = [call for call in session.calls if call.__api_method__ == "copyMessage"]
        assert copies[0].chat_id == -100100 and copies[0].message_thread_id == 123
        assert copies[1].chat_id == customer
    finally:
        await bot.session.close()


async def test_support_start_in_group_cannot_create_private_ticket():
    session = SupportSession()
    bot = Bot("123456:support-test-token", session=session)
    dp = Dispatcher()
    dp.include_router(get_support_router(-100100))
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=-999, type="supergroup"),
        from_user=User(id=100, is_bot=False, first_name="user"),
        text="/start",
    )
    try:
        await dp.feed_update(bot, Update(update_id=1, message=message))
        assert not any(call.__api_method__ == "createForumTopic" for call in session.calls)
    finally:
        await bot.session.close()
