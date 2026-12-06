"""The standalone session guard (`GuardedSession`, `BotSafety`): which bots, recipients and Telegram
methods a bot session may use. Moved with the guard from tests/port_reference (row 3.8); the photo
case used to wrap the session through the old `BotApplication` and now wraps it directly.
"""

import pytest
from aiogram import Bot
from aiogram.methods import SetWebhook
from aiogram.types import BufferedInputFile
from telegram_fakes import TOKEN, FakeSession

from shop_bot.standalone.safety import BotSafety, GuardedSession

PNG = b"\x89PNG\r\n\x1a\n"


def guarded(underlying, recipients=frozenset({"101"})):
    return Bot(
        TOKEN, session=GuardedSession(underlying, BotSafety(frozenset({"700001"}), recipients))
    )


def test_guard_denies_empty_allowlists_and_wrong_bot():
    with pytest.raises(ValueError):
        BotSafety(frozenset(), frozenset({"101"})).validate(TOKEN)
    with pytest.raises(ValueError):
        BotSafety(frozenset({"700002"}), frozenset({"101"})).validate(TOKEN)


async def test_session_denies_restored_recipient_without_network():
    underlying = FakeSession()
    bot = guarded(underlying)
    with pytest.raises(PermissionError):
        await bot.send_message(202, "закрыто")
    assert not underlying.calls
    await bot.send_message(101, "разрешено")
    assert len(underlying.calls) == 1


async def test_session_rejects_webhook_even_for_approved_bot():
    underlying = FakeSession()
    bot = guarded(underlying)
    with pytest.raises(PermissionError):
        await bot(SetWebhook(url="https://example.test/hook"))
    assert not underlying.calls


@pytest.mark.parametrize(
    "send",
    [
        lambda bot: bot.send_document(101, BufferedInputFile(b"%PDF-1.4", filename="doc.pdf")),
        lambda bot: bot.copy_message(101, 101, 1),
        lambda bot: bot.forward_message(101, 101, 1),
        lambda bot: bot.send_audio(101, BufferedInputFile(b"ID3", filename="a.mp3")),
    ],
    ids=["sendDocument", "copyMessage", "forwardMessage", "sendAudio"],
)
async def test_session_denies_methods_outside_the_allowlist_for_an_allowed_recipient(send):
    underlying = FakeSession()
    bot = guarded(underlying)
    with pytest.raises(PermissionError):
        await send(bot)
    assert not underlying.calls


async def test_photo_transport_rejects_a_png_over_two_megabytes():
    underlying = FakeSession()
    bot = guarded(underlying)
    with pytest.raises(PermissionError):
        await bot.send_photo(
            101, BufferedInputFile(PNG + b"\0" * (2_000_001 - len(PNG)), filename="qr.png")
        )
    assert not underlying.calls
    await bot.send_photo(
        101, BufferedInputFile(PNG + b"\0" * (2_000_000 - len(PNG)), filename="qr.png")
    )
    assert len(underlying.calls) == 1
    await bot.session.close()


async def test_photo_transport_accepts_only_local_png_and_same_guarded_recipient():
    underlying = FakeSession()
    bot = guarded(underlying)
    with pytest.raises(PermissionError):
        await bot.send_photo(101, "https://example.test/qr.png")
    with pytest.raises(PermissionError):
        await bot.send_photo(102, BufferedInputFile(PNG, filename="qr.png"))
    with pytest.raises(PermissionError):
        await bot.send_photo(101, BufferedInputFile(b"GIF89a", filename="qr.gif"))
    assert not underlying.calls
    await bot.send_photo(101, BufferedInputFile(PNG, filename="qr.png"))
    assert len(underlying.calls) == 1
    await bot.session.close()
