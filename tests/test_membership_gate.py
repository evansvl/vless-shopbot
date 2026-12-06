"""The old bot's channel gate (`shop_bot.port.membership`, flag off): what its `try` covers.

Review of ce1de59: only the membership check degrades to «не удалось проверить»; an error of
the handler after the check passes through and is logged by the caller.
"""

from types import SimpleNamespace

import pytest
from aiogram.types import ChatMemberMember, Message, User

from shop_bot.port.membership import Membership

UID = 777_004


def _event():
    return Message.model_validate(
        {
            "message_id": 1,
            "date": 1791384304,
            "chat": {"id": UID, "type": "private"},
            "from": {"id": UID, "is_bot": False, "first_name": "Пример"},
            "text": "/start",
        }
    )


def _gate(member):
    async def get_chat_member(chat, user_id):
        if isinstance(member, Exception):
            raise member
        return ChatMemberMember(user=User(id=user_id, is_bot=False, first_name="Пример"))

    shown = []

    async def show(*args, **kwargs):
        shown.append(args[2])

    application = SimpleNamespace(bot=SimpleNamespace(get_chat_member=get_chat_member), show=show)
    settings = SimpleNamespace(
        force_channel=True,
        subscription_channel="@example_vpn",
        subscription_channel_url="https://t.me/example_vpn",
        current_admin_ids=lambda: (),
    )
    return Membership(application, settings), shown


async def test_a_handler_error_after_the_check_is_not_swallowed():
    gate, shown = _gate("member")

    async def handler(event, data):
        raise PermissionError("a later Telegram call was refused")

    with pytest.raises(PermissionError):
        await gate(handler, _event(), {})
    assert shown == []


async def test_a_refused_check_shows_the_failed_check_screen():
    gate, shown = _gate(PermissionError("outside the configured channel"))

    async def handler(event, data):  # pragma: no cover - never reached
        raise AssertionError("the gate let a failed check through")

    await gate(handler, _event(), {})
    assert len(shown) == 1 and shown[0].startswith("Не удалось проверить подписку")
