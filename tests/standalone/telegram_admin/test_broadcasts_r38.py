"""Broadcasts in the Telegram admin: what the old bot's tests covered (row 3.8, commit 4a) [S].

From `tests/port_reference/test_admin_flow.py`, `test_admin_media_flow.py` and
`test_broadcast_environment_ui.py`, on the core bot over a real runtime on Postgres and the
bot's real `GuardedSession`; Telegram and the file download are fakes, as in `test_broadcasts`.

- Custom emoji after a UTF-16 surrogate pair stay emoji nodes, in a text and in a caption.
- A card without durable delivery never says «Доставлено».
- «Тест себе» is offered only with `local_test`, sends a separate message and keeps the
  review's «Сохранить» working; so does a text sent on the review.
- A photo sent on the review screen is not a new upload: no `getFile`, no download.
- An MP4 video is stored as `video/mp4` and «Тест себе» sends it with `sendVideo`.
- «Тест себе» sends nothing when the draft is stale (expired or cleared button), the server
  refuses `broadcasts_write`, or the media changes between the steps.
"""

from __future__ import annotations

import re
import struct
from datetime import timedelta

import pytest
from aiogram.methods import EditMessageText, GetFile, SendMessage, SendPhoto, SendVideo
from aiogram.types import BufferedInputFile, File

from shop_bot.standalone import media_guard
from shop_bot.standalone.context import SystemClock
from shop_bot.standalone.media_guard import BotMediaGuard
from vless_shopbot_core.errors import DomainError
from vless_shopbot_core.telegram_content import render_plain
from vless_shopbot_infrastructure import broadcast_media_registry
from vless_shopbot_infrastructure.broadcast_media import BroadcastMediaStore

from .test_broadcasts import Client, broadcasts, compose, jpeg, last, photo_message
from .test_identity import OWNER, Admin, message, press


def box(kind, *payload):
    data = b"".join(payload)
    return struct.pack(">I4s", len(data) + 8, kind) + data


def synthetic_mp4():
    """Smallest MP4 the media store accepts: one avc1 video track, self-contained dref
    (from the old `test_admin_media_flow`)."""
    sample = bytearray(78)
    struct.pack_into(">H", sample, 6, 1)  # data_reference_index
    struct.pack_into(">HH", sample, 24, 64, 64)  # width, height
    avc1 = box(b"avc1", bytes(sample), box(b"avcC", bytes([1, 0x42, 0, 0x1E, 0xFF, 0xE0, 0])))
    stbl = box(
        b"stbl",
        box(b"stsd", b"\x00" * 4, struct.pack(">I", 1), avc1),
        box(b"stts", b"\x00" * 8),
        box(b"stsc", b"\x00" * 8),
        box(b"stsz", b"\x00" * 12),
        box(b"stco", b"\x00" * 8),
    )
    dref = box(b"dref", b"\x00" * 4, struct.pack(">I", 1), box(b"url ", b"\x00\x00\x00\x01"))
    minf = box(b"minf", box(b"vmhd", b"\x00\x00\x00\x01" + b"\x00" * 8), box(b"dinf", dref), stbl)
    hdlr = box(b"hdlr", b"\x00" * 8 + b"vide" + b"\x00" * 12 + b"video\x00")
    mdia = box(b"mdia", box(b"mdhd", b"\x00" * 24), hdlr, minf)
    tkhd = box(b"tkhd", b"\x00\x00\x00\x03" + b"\x00" * 8 + struct.pack(">I", 1) + b"\x00" * 68)
    moov = box(b"moov", box(b"mvhd", b"\x00" * 100), box(b"trak", tkhd, mdia))
    return box(b"ftyp", b"isom\x00\x00\x02\x00", b"isomavc1") + moov + box(b"mdat", b"\x00" * 64)


@pytest.fixture
async def admin(running_installation, monkeypatch, tmp_path):
    """`test_broadcasts.admin`, with the uploaded file's bytes and path set per test."""
    monkeypatch.setattr(
        broadcast_media_registry,
        "configured_media_store",
        lambda settings: BroadcastMediaStore(tmp_path, signing_key=b"k" * 32),
    )
    world = Admin(running_installation, monkeypatch)
    world.photo = jpeg()
    world.upload = (world.photo, "photos/file_1.jpg")
    world.media_dir = tmp_path
    world.client = Client(world.photo)
    world.bot.session.media.http_factory = world.client
    fake = world.session.make_request

    async def make_request(bot, method, timeout=None):
        if isinstance(method, GetFile):
            world.session.calls.append(method)
            data, path = world.upload
            return File(
                file_id=method.file_id,
                file_unique_id="unique-1",
                file_size=len(data),
                file_path=path,
            )
        return await fake(bot, method, timeout)

    monkeypatch.setattr(world.session, "make_request", make_request)
    try:
        yield world
    finally:
        await world.close()


def local_test(admin, monkeypatch, value=True):
    monkeypatch.setattr(admin.console.real.settings, "local_test", value, raising=False)


def emoji_after_surrogate():
    """«😀 🎁 Привет»: 😀 is two UTF-16 units, so 🎁 starts at unit 3, not at character 2."""
    entity = {"type": "custom_emoji", "offset": 3, "length": 2, "custom_emoji_id": "123456"}
    return "😀 🎁 Привет", [entity]


EMOJI = {"type": "emoji", "id": "123456", "fallback": "🎁", "label": "Эмодзи"}


def sends(admin):
    return [c for c in admin.session.calls if isinstance(c, (SendPhoto, SendVideo))]


def guard_is_idle(admin):
    guard = admin.bot.session.media
    return not guard._registry and not guard.has_scope()


# Custom emoji and UTF-16


async def test_a_custom_emoji_after_a_surrogate_pair_is_kept_in_a_text_broadcast(admin):
    await compose(admin)
    text, entities = emoji_after_surrogate()
    sent = message(text, OWNER)
    sent["message"]["entities"] = entities
    await admin.feed(sent)
    await admin.feed(press(admin.button("Сохранить"), OWNER))
    [job] = broadcasts(admin)
    nodes = job.payload["nodes"]
    assert render_plain(nodes) == text
    assert nodes[0]["children"][1] == EMOJI


async def test_a_custom_emoji_after_a_surrogate_pair_is_kept_in_a_photo_caption(admin):
    await compose(admin)
    text, entities = emoji_after_surrogate()
    update = photo_message(admin, caption=text)
    update["message"]["caption_entities"] = entities
    await admin.feed(update)
    assert "Вложение: фото" in last(admin).text
    await admin.feed(press(admin.button("Сохранить"), OWNER))
    [job] = broadcasts(admin)
    assert job.payload["nodes"][0]["children"][1] == EMOJI
    assert job.payload["media"]["mime"] == "image/jpeg"


# The broadcast card


@pytest.mark.parametrize("durable", [False, True])
async def test_a_card_without_durable_delivery_never_claims_telegram_delivery(
    admin, monkeypatch, durable
):
    real = admin.console.real.bot_broadcast_detail

    def detail(actor, job):
        result = real(actor, job)
        return result if durable else {**result, "delivery": "local_artifact_only"}

    monkeypatch.setattr(admin.console.real, "bot_broadcast_detail", detail)
    await compose(admin)
    await admin.feed(message("Новость", OWNER))
    await admin.feed(press(admin.button("Сохранить"), OWNER))
    card = last(admin).text
    assert ("Доставлено" in card) is durable
    assert ("Локально обработано" in card) is not durable
    assert ("Реальная отправка не выполнялась" in card) is not durable


# The review: «Тест себе» and «Сохранить»


@pytest.mark.parametrize("enabled", [False, True])
async def test_the_review_offers_test_self_only_with_local_test(admin, monkeypatch, enabled):
    local_test(admin, monkeypatch, enabled)
    await compose(admin)
    await admin.feed(message("Сообщение", OWNER))
    labels = [b.text for row in last(admin).reply_markup.inline_keyboard for b in row]
    assert any("Тест себе" in label for label in labels) is enabled
    assert any("Сохранить" in label for label in labels)


async def test_test_self_sends_a_separate_message_and_keeps_save_working(admin, monkeypatch):
    local_test(admin, monkeypatch)
    await compose(admin)
    sent = message("Тестовый текст", OWNER)
    sent["message"]["entities"] = [{"type": "bold", "offset": 0, "length": 8}]
    await admin.feed(sent)
    review = last(admin)
    save = admin.button("Сохранить")
    admin.console.calls.clear()
    before = len(admin.session.calls)
    await admin.feed(press(admin.button("Тест себе"), OWNER))
    screens = [
        c for c in admin.session.calls[before:] if isinstance(c, (SendMessage, EditMessageText))
    ]
    # A new message with the draft itself; the review stays as it was.
    assert [type(c) for c in screens] == [SendMessage]
    assert screens[0].chat_id == OWNER and screens[0].text == "<b>Тестовый</b> текст"
    assert "bot_broadcast_create" not in admin.console.calls and broadcasts(admin) == []
    assert "Предпросмотр рассылки" in review.text
    await admin.feed(press(save, OWNER))
    [job] = broadcasts(admin)
    assert render_plain(job.payload["nodes"]) == "Тестовый текст"


async def test_a_text_sent_on_the_review_keeps_its_save_working(admin):
    await compose(admin)
    await admin.feed(message("Новая цена тарифа", OWNER))
    save = admin.button("Сохранить")
    await admin.feed(message("Сохранить", OWNER))
    await admin.feed(press(save, OWNER))
    [job] = broadcasts(admin)
    assert render_plain(job.payload["nodes"]) == "Новая цена тарифа"
    assert "Статус: Черновик" in last(admin).text


async def test_a_photo_sent_on_the_review_is_refused_before_getfile(admin):
    await compose(admin)
    await admin.feed(message("Новость", OWNER))
    assert "Предпросмотр рассылки" in last(admin).text
    admin.console.calls.clear()
    await admin.feed(photo_message(admin))
    assert not [c for c in admin.session.calls if isinstance(c, GetFile)]
    assert admin.client.urls == [] and "register_media" not in admin.console.calls
    assert "bot_broadcast_caption" not in admin.console.calls


# Video


async def test_a_video_is_stored_as_mp4_and_test_self_sends_it_as_a_video(admin, monkeypatch):
    local_test(admin, monkeypatch)
    video = synthetic_mp4()
    admin.upload = (video, "videos/file_1.mp4")
    admin.client.data = video
    await compose(admin)
    update = photo_message(admin, caption="Видео-новость")
    body = update["message"]
    del body["photo"]
    body["video"] = {
        "file_id": "incoming-1",
        "file_unique_id": "unique-1",
        "file_size": len(video),
        "width": 64,
        "height": 64,
        "duration": 1,
        "mime_type": "video/mp4",
    }
    await admin.feed(update)
    assert "Вложение: видео MP4" in last(admin).text, last(admin).text
    await admin.feed(press(admin.button("Тест себе"), OWNER))
    assert [type(c) for c in sends(admin)] == [SendVideo]
    [sent] = sends(admin)
    assert sent.chat_id == OWNER and sent.video.data == video
    await admin.feed(press(admin.button("Сохранить"), OWNER))
    [job] = broadcasts(admin)
    assert job.payload["media"]["mime"] == "video/mp4"
    assert job.payload["media"]["size_bytes"] == len(video)


# «Тест себе» with a stale draft, a lost capability or changed media sends nothing


async def reviewed_photo(admin, monkeypatch):
    """A photo draft on review with «Тест себе»; returns the button's callback data."""
    local_test(admin, monkeypatch)
    await compose(admin)
    await admin.feed(photo_message(admin, caption="Тестовая новость"))
    assert "Вложение: фото" in last(admin).text
    return admin.button("Тест себе")


async def test_test_self_after_the_menu_expired_sends_nothing(admin, monkeypatch):
    token = await reviewed_photo(admin, monkeypatch)
    real = SystemClock.now
    monkeypatch.setattr(SystemClock, "now", lambda self: real(self) + timedelta(seconds=901))
    admin.console.calls.clear()
    await admin.feed(press(token, OWNER))
    assert sends(admin) == [] and guard_is_idle(admin)
    assert "resolve_media" not in admin.console.calls


async def test_test_self_after_start_cleared_the_draft_sends_nothing(admin, monkeypatch):
    token = await reviewed_photo(admin, monkeypatch)
    await admin.feed(message("/start", OWNER))
    admin.console.calls.clear()
    await admin.feed(press(token, OWNER))
    assert sends(admin) == [] and guard_is_idle(admin)
    assert "resolve_media" not in admin.console.calls


@pytest.mark.parametrize("boundary", ["authorized", "resolve_media", "actual_send"])
async def test_test_self_sends_nothing_once_the_server_refuses_broadcasts_write(
    admin, monkeypatch, boundary
):
    """The host saw the capability; the server refuses it from `boundary` on."""
    token = await reviewed_photo(admin, monkeypatch)
    real = admin.console.real
    refused = {"now": boundary == "authorized"}
    authorize_admin, resolve_media = real.authorize_admin, real.resolve_media
    authorize_send = BotMediaGuard.authorize_send

    def authorize(actor, capability="users_read"):
        if refused["now"] and capability == "broadcasts_write":
            raise DomainError("staff_permission_denied", "Только владельцу.", 403)
        return authorize_admin(actor, capability)

    def resolve(actor, media):
        result = resolve_media(actor, media)
        refused["now"] = refused["now"] or boundary == "resolve_media"
        return result

    async def send(self, bot, method):
        refused["now"] = True
        return await authorize_send(self, bot, method)

    monkeypatch.setattr(real, "authorize_admin", authorize)
    monkeypatch.setattr(real, "resolve_media", resolve)
    if boundary == "actual_send":
        monkeypatch.setattr(BotMediaGuard, "authorize_send", send)
    await admin.feed(press(token, OWNER))  # the guard's refusal fails the update
    assert sends(admin) == [] and guard_is_idle(admin)
    assert broadcasts(admin) == []


@pytest.mark.parametrize("boundary", ["authorized", "resolve_media", "actual_send"])
async def test_test_self_sends_nothing_when_the_media_changes(admin, monkeypatch, boundary):
    """`authorized`: the stored file changed after the review; `resolve_media`: the server
    resolves another asset; `actual_send`: another file is in the send."""
    token = await reviewed_photo(admin, monkeypatch)
    real = admin.console.real
    if boundary == "authorized":
        [stored] = [p for p in admin.media_dir.iterdir() if re.fullmatch("[0-9a-f]{32}", p.name)]
        stored.write_bytes(stored.read_bytes()[:-1] + b"\x00")
    elif boundary == "resolve_media":
        resolve_media = real.resolve_media

        def resolve(actor, media):
            result = resolve_media(actor, media)
            other = {**result["reference"], "asset_id": "c" * 32}
            return {**result, "reference": other}

        monkeypatch.setattr(real, "resolve_media", resolve)
    else:
        authorize_send = BotMediaGuard.authorize_send

        async def send(self, bot, method):
            other = BufferedInputFile(method.photo.data[:-1] + b"\x00", method.photo.filename)
            return await authorize_send(self, bot, method.model_copy(update={"photo": other}))

        monkeypatch.setattr(BotMediaGuard, "authorize_send", send)
    await admin.feed(press(token, OWNER))  # the guard's refusal fails the update
    assert sends(admin) == [] and guard_is_idle(admin)


async def test_test_self_sends_nothing_once_the_send_scope_expired(admin, monkeypatch):
    token = await reviewed_photo(admin, monkeypatch)
    authorize_send = BotMediaGuard.authorize_send
    real = media_guard.monotonic

    async def send(self, bot, method):
        monkeypatch.setattr(media_guard, "monotonic", lambda: real() + 31)
        return await authorize_send(self, bot, method)

    monkeypatch.setattr(BotMediaGuard, "authorize_send", send)
    await admin.feed(press(token, OWNER))  # the guard's refusal fails the update
    assert sends(admin) == [] and guard_is_idle(admin)
