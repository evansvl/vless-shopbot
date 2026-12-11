from datetime import UTC, datetime

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from shop_bot.bot.handlers import get_user_router
from shop_bot.bot.middlewares import SafetyMiddleware
from shop_bot.bot.storage import SQLiteStorage
from shop_bot.db.repositories import get_user, register_user_if_not_exists
from shop_bot.db.settings import update_setting
from shop_bot.db.subscriptions import get_user_keys


class TelegramSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if method.__api_method__ == "getMe":
            return User(id=123456, is_bot=True, first_name="Shop", username="shop_bot")
        if method.__api_method__ == "getChatMember":
            from aiogram.types import ChatMemberMember

            return ChatMemberMember(user=User(id=100, is_bot=False, first_name="Test"))
        if method.__api_method__ in ("sendMessage", "editMessageText", "sendPhoto"):
            return Message(
                message_id=1,
                date=datetime.now(UTC),
                chat=Chat(id=100, type="private"),
                text=getattr(method, "text", None),
            )
        return True


async def setup_bot():
    session = TelegramSession()
    bot = Bot("123456:testing-token", session=session)
    dp = Dispatcher(storage=SQLiteStorage(), events_isolation=SimpleEventIsolation())
    dp.message.outer_middleware(SafetyMiddleware())
    dp.callback_query.outer_middleware(SafetyMiddleware())
    dp.include_router(get_user_router())
    return bot, dp, session


def update(text=None, callback=None, user_id=100):
    user = User(id=user_id, is_bot=False, first_name="Test <user>")
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=user_id, type="private"),
        from_user=user,
        text=text,
    )
    if callback:
        return Update(
            update_id=1,
            callback_query=CallbackQuery(
                id="1", from_user=user, chat_instance="1", data=callback, message=message
            ),
        )
    return Update(update_id=1, message=message)


async def test_start_menu_and_trial_with_mocked_remnawave(customer, remote):
    bot, dp, session = await setup_bot()
    try:
        await dp.feed_update(bot, update(text="/start"))
        assert any("Главное меню" in (getattr(call, "text", "") or "") for call in session.calls)
        await dp.feed_update(bot, update(callback="get_trial"))
        assert len(get_user_keys(customer)) == 1
        assert any("Ваш ключ #1" in (getattr(call, "text", "") or "") for call in session.calls)
        await dp.feed_update(bot, update(callback="show_qr_1"))
        assert any(call.__api_method__ == "sendPhoto" for call in session.calls)
    finally:
        await bot.session.close()
        await dp.storage.close()


async def test_purchase_callbacks_and_fsm_back(customer):
    bot, dp, session = await setup_bot()
    try:
        for callback in (
            "buy_new_key",
            "buy_1_new_0",
            "back_to_plans",
            "buy_1_new_0",
            "skip_email",
            "back_to_email_prompt",
        ):
            await dp.feed_update(bot, update(callback=callback))
        assert any("email" in (getattr(call, "text", "") or "") for call in session.calls)
        assert not any(
            "Произошла ошибка" in (getattr(call, "text", "") or "") for call in session.calls
        )
        state = dp.fsm.get_context(bot=bot, chat_id=100, user_id=100)
        assert await state.get_state() == "PaymentProcess:waiting_for_email"
    finally:
        await bot.session.close()


async def test_forced_subscription_without_terms_does_not_bypass_onboarding():
    register_user_if_not_exists(100, "new")
    update_setting("channel_url", "https://t.me/example")
    bot, dp, session = await setup_bot()
    try:
        await dp.feed_update(bot, update(text="/start"))
        assert not get_user(100)["agreed_to_terms"]
        await dp.feed_update(bot, update(callback="buy_new_key"))
        assert not get_user(100)["agreed_to_terms"]
        await dp.feed_update(bot, update(callback="check_subscription_and_agree"))
        assert get_user(100)["agreed_to_terms"]
    finally:
        await bot.session.close()


async def test_broadcast_admin_filter(customer):
    update_setting("admin_telegram_id", "999")
    bot, dp, session = await setup_bot()
    try:
        await dp.feed_update(bot, update(callback="start_broadcast"))
        assert not any(call.__api_method__ == "sendMessage" for call in session.calls)
    finally:
        await bot.session.close()
