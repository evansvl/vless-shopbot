"""Broadcasts in the Telegram admin (row 3.7, commit 11) [S].

A real runtime on Postgres and the bot's real `GuardedSession`; Telegram and the file download
are fakes. A file reaches the server only through the session's media guard; a caption that
cannot be saved stops the upload before `getFile`; a reviewed draft saved twice is one
broadcast; start needs a confirmation.
"""

from __future__ import annotations

import io

import pytest
from aiogram.methods import GetFile
from aiogram.types import File
from PIL import Image
from sqlalchemy import func, select

from sunrise_infrastructure import broadcast_media_registry
from sunrise_infrastructure.broadcast_media import BroadcastMediaStore
from sunrise_infrastructure.db import Job

from .drafts import refused_after_losing, stale_for_second_admin
from .test_identity import OWNER, Admin, message, press


def jpeg():
    buffer = io.BytesIO()
    Image.new("RGB", (32, 24), "red").save(buffer, format="JPEG")
    return buffer.getvalue()


class Response:
    def __init__(self, data):
        self.status, self.headers, self.data = 200, {}, data
        self.content = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def iter_chunked(self, size):
        yield self.data


class Client:
    """The guard's `http_factory`: answers the one download with the file's bytes."""

    def __init__(self, data):
        self.data, self.urls = data, []

    def __call__(self, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, **kwargs):
        self.urls.append(url)
        return Response(self.data)


@pytest.fixture
async def admin(running_installation, monkeypatch, tmp_path):
    monkeypatch.setattr(
        broadcast_media_registry,
        "configured_media_store",
        lambda settings: BroadcastMediaStore(tmp_path, signing_key=b"k" * 32),
    )
    world = Admin(running_installation, monkeypatch)
    world.photo = jpeg()
    world.client = Client(world.photo)
    world.bot.session.media.http_factory = world.client
    fake = world.session.make_request

    async def make_request(bot, method, timeout=None):
        if isinstance(method, GetFile):
            world.session.calls.append(method)
            return File(
                file_id=method.file_id,
                file_unique_id="unique-1",
                file_size=len(world.photo),
                file_path="photos/file_1.jpg",
            )
        return await fake(bot, method, timeout)

    monkeypatch.setattr(world.session, "make_request", make_request)
    try:
        yield world
    finally:
        await world.close()


def last(admin):
    return admin.screens()[-1]


def broadcasts(admin):
    with admin.runtime.db.transaction() as session:
        return list(session.scalars(select(Job).where(Job.kind == "broadcast")))


def photo_message(admin, caption="Новость", size=None, uid=OWNER):
    update = message("", uid)
    body = update["message"]
    del body["text"]
    body["photo"] = [
        {
            "file_id": "incoming-1",
            "file_unique_id": "unique-1",
            "width": 32,
            "height": 24,
            "file_size": size or len(admin.photo),
        }
    ]
    if caption is not None:
        body["caption"] = caption
    return update


async def compose(admin):
    await admin.feed(message("/start", OWNER))
    await admin.feed(press(admin.button("Админ-панель"), OWNER))
    await admin.feed(press(admin.button("Рассылки"), OWNER))
    await admin.feed(press(admin.button("Создать рассылку"), OWNER))
    assert "Отправьте текст рассылки" in last(admin).text


async def test_a_text_broadcast_is_saved_once_and_started_after_a_confirmation(admin):
    await compose(admin)
    sent = message("Скидки <скоро>", OWNER)
    sent["message"]["entities"] = [{"type": "bold", "offset": 0, "length": 6}]
    await admin.feed(sent)
    screen = last(admin)
    assert "Получателей рассылки:" in screen.text and "<b>Скидки</b> &lt;скоро&gt;" in screen.text
    assert broadcasts(admin) == []
    token = admin.button("Сохранить")
    await admin.feed(press(token, OWNER))
    await admin.feed(press(token, OWNER))
    [job] = broadcasts(admin)
    assert job.state == "draft" and "Статус: Черновик" in last(admin).text
    await admin.feed(press(admin.button("Начать рассылку"), OWNER))
    assert "Действие: Начать рассылку" in last(admin).text
    assert broadcasts(admin)[0].state == "draft"
    await admin.feed(press(admin.button("Сохранить"), OWNER))
    assert broadcasts(admin)[0].state == "pending"


async def test_a_photo_goes_through_the_media_guard_into_the_broadcast(admin):
    await compose(admin)
    await admin.feed(photo_message(admin))
    screen = last(admin)
    assert "Вложение: фото" in screen.text, screen.text
    assert [c.file_id for c in admin.session.calls if isinstance(c, GetFile)] == ["incoming-1"]
    assert len(admin.client.urls) == 1 and admin.client.urls[0].endswith("/photos/file_1.jpg")
    await admin.feed(press(admin.button("Сохранить"), OWNER))
    [job] = broadcasts(admin)
    assert job.payload["media"]["mime"] == "image/jpeg"
    assert job.payload["media"]["size_bytes"] == len(admin.photo)


@pytest.mark.parametrize(
    ("caption", "size", "error"),
    [(None, None, "Введите текст сообщения"), ("Новость", 2_000_001, "Файл не связан")],
)
async def test_a_file_that_cannot_be_saved_is_never_downloaded(admin, caption, size, error):
    await compose(admin)
    await admin.feed(photo_message(admin, caption=caption, size=size))
    assert error in last(admin).text
    assert not [c for c in admin.session.calls if isinstance(c, GetFile)]
    assert admin.client.urls == []
    # The input stays open: a text after it is still the broadcast.
    await admin.feed(message("Текст", OWNER))
    assert "Получателей рассылки" in last(admin).text


async def test_a_removed_admin_s_photo_reaches_no_guard_and_no_console(admin):
    from shop_bot.db.settings import update_setting

    await compose(admin)
    update_setting("admin_telegram_id", "102")
    admin.console.calls.clear()
    await admin.feed(photo_message(admin))
    assert not [c for c in admin.session.calls if isinstance(c, GetFile)]
    assert admin.console.calls == [] and admin.client.urls == []


async def test_without_broadcasts_write_there_is_no_section(admin, monkeypatch):
    real = admin.console.real.capabilities

    def without(actor):
        info = real(actor)
        return {**info, "capabilities": sorted(set(info["capabilities"]) - {"broadcasts_write"})}

    await admin.feed(message("/start", OWNER))
    await admin.feed(press(admin.button("Админ-панель"), OWNER))
    token = admin.button("Рассылки")
    monkeypatch.setattr(admin.console.real, "capabilities", without)
    await admin.feed(press(token, OWNER))
    assert "Действие недоступно" in last(admin).text
    assert "bot_broadcast_list" not in admin.console.calls
    with admin.runtime.db.transaction() as session:
        assert (
            session.scalar(select(func.count()).select_from(Job).where(Job.kind == "broadcast"))
            == 0
        )


async def test_the_guard_asks_the_server_before_the_download(admin, monkeypatch):
    """The media authorizer is `authorize_admin(actor, "broadcasts_write")` on the server."""
    from sunrise_core.errors import DomainError

    await compose(admin)
    real = admin.console.real.authorize_admin

    def refuse(actor, capability="users_read"):
        if capability == "broadcasts_write":
            raise DomainError(
                "staff_permission_denied", "Это действие доступно только владельцу.", 403
            )
        return real(actor, capability)

    monkeypatch.setattr(admin.console.real, "authorize_admin", refuse)
    await admin.feed(photo_message(admin))
    assert "Файл не связан" in last(admin).text
    assert not [c for c in admin.session.calls if isinstance(c, GetFile)]
    assert "register_media" not in admin.console.calls and admin.client.urls == []


async def test_a_local_test_sends_the_photo_to_the_owner_through_the_guard(admin, monkeypatch):
    from aiogram.methods import SendPhoto

    monkeypatch.setattr(admin.console.real.settings, "local_test", True, raising=False)
    await compose(admin)
    await admin.feed(photo_message(admin, caption="Тестовая новость"))
    await admin.feed(press(admin.button("Тест себе"), OWNER))
    [photo] = [c for c in admin.session.calls if isinstance(c, SendPhoto)]
    assert photo.chat_id == OWNER and photo.photo.data == admin.photo
    assert admin.screens()[-1].text == "Тестовая новость"
    assert broadcasts(admin) == []


async def test_losing_broadcasts_write_before_save_refuses_it(admin, monkeypatch):
    await compose(admin)
    await admin.feed(message("Новость", OWNER))
    token = admin.button("Сохранить")
    await refused_after_losing(
        admin, monkeypatch, "broadcasts_write", token, "bot_broadcast_create"
    )


async def test_a_second_admin_gets_the_stale_screen_for_the_owner_s_broadcast(admin):
    await compose(admin)
    await admin.feed(message("Новость", OWNER))
    await stale_for_second_admin(admin, admin.button("Сохранить"), "bot_broadcast_create")
