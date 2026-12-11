"""Cabinet login from the bot: `/start web_<token>` and «Подтвердить вход» (row 3.7, design 5) [S].

The real cabinet router of `standalone_app` over a real `Runtime` on Postgres and `TelegramAuth`
on (fake) Redis. The login token never leaves the server side: the button holds an `m:` token
of the user's conversation, and the logs carry only a digest of it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from datetime import timedelta

import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from sqlalchemy import select

from vless_shopbot_infrastructure.db import Account, Block
from vless_shopbot_infrastructure.telegram_auth import TelegramAuth

from .test_identity import STRANGER, Admin, message, press

CODE = "424242"
OTHER = 777_002


def _flow(runtime, *, ttl=600, status="pending"):
    """A pending login as `begin_deep_link` leaves it in Redis; returns its token."""
    auth = TelegramAuth(runtime.accounts)
    token = secrets.token_urlsafe(24)
    flow = {
        "browser_hash": "0" * 64,
        "code": CODE,
        "status": status,
        "expires_at": int(time.time()) + ttl,
    }
    auth.redis.set(auth._deep_link_key(token), json.dumps(flow), ex=ttl)
    return token


def _stored(runtime, token):
    auth = TelegramAuth(runtime.accounts)
    raw = auth.redis.get(auth._deep_link_key(token))
    return json.loads(raw) if raw else None


@pytest.fixture
async def bot(running_installation, monkeypatch):
    from shop_bot.db.settings import update_setting

    update_setting("service_name", "Example VPN")
    world = Admin(running_installation, monkeypatch)
    try:
        yield world
    finally:
        await world.close()


def _answers(world):
    return [c for c in world.session.calls if isinstance(c, AnswerCallbackQuery)]


async def test_the_start_link_shows_the_code_with_the_brand_and_an_opaque_button(bot):
    token = _flow(bot.runtime)
    await bot.feed(message(f"/start web_{token}", STRANGER))
    [prompt] = [c for c in bot.screens() if CODE in c.text]
    assert isinstance(prompt, SendMessage)
    assert "Example VPN" in prompt.text and "VLESS Shop" not in prompt.text
    data = bot.button("Подтвердить вход")
    assert data.startswith("m:") and token not in data
    assert _stored(bot.runtime, token)["status"] == "pending"


async def test_a_press_approves_once_for_the_presser_and_replaces_the_prompt(bot):
    token = _flow(bot.runtime)
    await bot.feed(message(f"/start web_{token}", STRANGER))
    data = bot.button("Подтвердить вход")
    await bot.feed(press(data, STRANGER))
    flow = _stored(bot.runtime, token)
    assert (flow["status"], flow["telegram_id"]) == ("approved", str(STRANGER))
    assert _answers(bot)[-1].text == "Вход подтверждён"
    done = bot.screens()[-1]
    assert isinstance(done, EditMessageText) and done.text.startswith("Вход подтверждён.")
    assert done.reply_markup is None or not done.reply_markup.inline_keyboard
    # The same button again: the request is no longer pending.
    await bot.feed(press(data, STRANGER))
    assert (_answers(bot)[-1].text, _answers(bot)[-1].show_alert) == (
        "Запрос уже подтверждён или истёк. Создайте новый.",
        True,
    )


async def test_two_presses_at_once_approve_once(bot):
    token = _flow(bot.runtime)
    await bot.feed(message(f"/start web_{token}", STRANGER))
    data = bot.button("Подтвердить вход")
    await asyncio.gather(bot.feed(press(data, STRANGER)), bot.feed(press(data, STRANGER)))
    texts = [answer.text for answer in _answers(bot)]
    assert texts.count("Вход подтверждён") == 1
    assert texts.count("Запрос уже подтверждён или истёк. Создайте новый.") == 1
    assert _stored(bot.runtime, token)["telegram_id"] == str(STRANGER)


async def test_another_user_cannot_press_the_button(bot):
    token = _flow(bot.runtime)
    await bot.feed(message(f"/start web_{token}", STRANGER))
    data = bot.button("Подтвердить вход")
    await bot.feed(press(data, OTHER))
    assert _stored(bot.runtime, token)["status"] == "pending"
    assert "Вход подтверждён" not in [answer.text for answer in _answers(bot)]


async def test_an_expired_or_unknown_request_says_so(bot):
    await bot.feed(message(f"/start web_{secrets.token_urlsafe(24)}", STRANGER))
    assert bot.screens()[-1].text == "Запрос входа истёк. Вернитесь на сайт и создайте новый."
    token = _flow(bot.runtime, status="approved")
    await bot.feed(message(f"/start web_{token}", STRANGER))
    assert bot.screens()[-1].text == "Запрос входа истёк. Вернитесь на сайт и создайте новый."


@pytest.mark.parametrize(
    "text",
    [
        "/start web_{short}",
        "/start web_{token} extra",
        "/start web_{token}!",
        "/startweb_{token}",
        "/start  web_{token}",
        "/start web_{long}",
        "/start@ web_{token}",
    ],
)
async def test_only_the_exact_start_link_reaches_the_login(bot, text):
    token = _flow(bot.runtime)
    short, long = "a" * 31, "b" * 65
    await bot.feed(message(text.format(token=token, short=short, long=long), STRANGER))
    # The core's /start answers: the login router did not take the update at all.
    assert not any(CODE in call.text for call in bot.screens())
    assert all("Запрос входа" not in call.text for call in bot.screens())
    assert "Example VPN" in bot.screens()[-1].text
    assert _stored(bot.runtime, token)["status"] == "pending"


async def test_a_banned_customer_gets_the_ban_screen_not_the_code(bot):
    await bot.feed(message("/start", STRANGER))
    now = bot.runtime.commerce.clock.now() if hasattr(bot.runtime.commerce, "clock") else None
    with bot.runtime.db.transaction() as session:
        account = session.scalar(select(Account).where(Account.telegram_id == STRANGER))
        from datetime import UTC, datetime

        now = now or datetime.now(UTC)
        session.add(
            Block(
                context=f"account:{account.id}",
                rule="owner",
                count=1,
                threshold=1,
                started_at=now,
                ends_at=now + timedelta(days=1),
            )
        )
    token = _flow(bot.runtime)
    await bot.feed(message(f"/start web_{token}", STRANGER))
    assert not any(CODE in call.text for call in bot.screens())
    assert "заблокир" in bot.screens()[-1].text.lower()
    assert _stored(bot.runtime, token)["status"] == "pending"


async def test_the_login_token_never_reaches_the_logs(bot, caplog):
    caplog.set_level(logging.DEBUG)
    token = _flow(bot.runtime)
    await bot.feed(message(f"/start web_{token}", STRANGER))
    data = bot.button("Подтвердить вход")
    await asyncio.gather(bot.feed(press(data, STRANGER)), bot.feed(press(data, STRANGER)))
    await bot.feed(message(f"/start web_{secrets.token_urlsafe(24)}", STRANGER))
    logged = [record for record in caplog.records]
    assert any("operation=cabinet_login" in record.getMessage() for record in logged)
    for record in logged:
        assert token not in record.getMessage() and token not in str(record.args)


async def test_a_non_member_of_a_required_channel_can_approve(running_installation, monkeypatch):
    """The login router is outside the channel gate (design 5): the cabinet needs no channel."""
    from aiogram.methods import GetChatMember
    from aiogram.types import ChatMemberLeft, User

    from shop_bot.db.settings import update_setting

    update_setting("service_name", "Example VPN")
    update_setting("channel_url", "https://t.me/example_vpn")
    update_setting("force_subscription", "true")
    world = Admin(running_installation, monkeypatch)
    answer, asked = world.session.make_request, []

    async def make_request(bot, method, timeout=None):
        if isinstance(method, GetChatMember):
            asked.append(method.chat_id)
            return ChatMemberLeft(user=User(id=method.user_id, is_bot=False, first_name="Пример"))
        return await answer(bot, method, timeout)

    monkeypatch.setattr(world.session, "make_request", make_request)
    try:
        await world.feed(message("/start", STRANGER))
        assert asked == ["@example_vpn"]  # the gate is on and the user is not a member
        assert "Подписка на канал" in world.screens()[-1].text
        token = _flow(running_installation)
        await world.feed(message(f"/start web_{token}", STRANGER))
        assert CODE in world.screens()[-1].text
        await world.feed(press(world.button("Подтвердить вход"), STRANGER))
        assert _stored(running_installation, token)["status"] == "approved"
        assert asked == ["@example_vpn"]  # the login never asked about the channel
    finally:
        await world.close()
