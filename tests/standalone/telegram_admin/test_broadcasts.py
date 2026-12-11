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

from shop_bot.standalone.media_guard import BotMediaGuard
from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure import broadcast_media_registry
from vless_shopbot_infrastructure.broadcast_media import BroadcastMediaStore
from vless_shopbot_infrastructure.db import Account, Job

from .drafts import refused_after_losing, snapshot, stale_for_second_admin
from .test_identity import OWNER, SECOND, Admin, message, press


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


async def compose(admin, uid=OWNER):
    await admin.feed(message("/start", uid))
    await admin.feed(press(admin.button("Админ-панель"), uid))
    await admin.feed(press(admin.button("Рассылки"), uid))
    await admin.feed(press(admin.button("Создать рассылку"), uid))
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


async def test_a_photo_goes_through_the_media_guard_into_the_broadcast(admin, monkeypatch):
    downloads = []
    real = BotMediaGuard.download_approved_file

    async def spy(self, bot, file):
        downloads.append(file.file_path)
        return await real(self, bot, file)

    monkeypatch.setattr(BotMediaGuard, "download_approved_file", spy)
    await compose(admin)
    await admin.feed(photo_message(admin))
    assert downloads == ["photos/file_1.jpg"]  # the bytes came through the guard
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
    from vless_shopbot_core.errors import DomainError

    await compose(admin)
    real = admin.console.real.authorize_admin

    def refuse(actor, capability="users_read"):
        if capability == "broadcasts_write":
            raise DomainError(
                "staff_permission_denied", "Это действие доступно только владельцу.", 403
            )
        return real(actor, capability)

    monkeypatch.setattr(admin.console.real, "authorize_admin", refuse)
    # The caption check refuses too (`bot_broadcast_caption`); passed here, so the refusal
    # comes from the guard's own authorizer.
    monkeypatch.setattr(admin.console.real, "bot_broadcast_caption", lambda actor, nodes: True)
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


async def test_a_caption_too_long_for_a_media_message_is_never_downloaded(admin):
    """1024 units with the «Сообщение <app>» title: checked before the media scope opens."""
    await compose(admin)
    admin.console.calls.clear()
    await admin.feed(photo_message(admin, caption="я" * 1100))
    assert "1024" in last(admin).text
    assert not [c for c in admin.session.calls if isinstance(c, GetFile)]
    assert admin.client.urls == [] and "register_media" not in admin.console.calls


async def test_an_admin_without_broadcasts_write_cannot_start_a_broadcast(admin, monkeypatch):
    """A role without `broadcasts_write`: the bot shows «недоступно», the server refuses."""
    from vless_shopbot_infrastructure import staff_permissions
    from vless_shopbot_infrastructure.broadcasts import BroadcastService

    await compose(admin, SECOND)
    await admin.feed(message("Новость", SECOND))
    await admin.feed(press(admin.button("Сохранить"), SECOND))
    [job] = broadcasts(admin)
    await admin.feed(press(admin.button("Начать рассылку"), SECOND))
    token = admin.button("Сохранить")
    monkeypatch.setattr(
        staff_permissions,
        "ADMIN_CAPABILITIES",
        staff_permissions.ADMIN_CAPABILITIES - {"broadcasts_write"},
    )
    before = snapshot(admin.runtime)
    await admin.feed(press(token, SECOND))
    assert last(admin).chat_id == SECOND and "Действие недоступно" in last(admin).text
    with admin.runtime.db.transaction() as session:
        second = session.scalar(select(Account.id).where(Account.telegram_id == SECOND))
    real = admin.console.real
    service = BroadcastService(admin.runtime.admin.commerce, real.settings)
    calls = (
        lambda: real.bot_broadcast_start(second, job.id, "Пример причины", confirmed=True),
        lambda: real.bot_broadcast_start(second, job.id, "", confirmed=True),
        lambda: service.start(second, job.id, "Пример причины"),
    )
    for call in calls:
        with pytest.raises(DomainError) as error:
            call()
        assert error.value.code in {"not_found", "staff_permission_denied"}
    assert snapshot(admin.runtime) == before and broadcasts(admin)[0].state == "draft"


async def test_two_saves_of_one_draft_at_the_same_moment_are_one_broadcast(admin, monkeypatch):
    """One admin: «a» holds after its insert, «b» waits in Postgres (`Overlap`; the actor's row
    lock of `require_in` serializes them), then returns the broadcast of «a»."""
    import asyncio

    from vless_shopbot_infrastructure.broadcasts import BroadcastService

    from ..races import Overlap, race_sync

    await admin.feed(message("/start", OWNER))
    with admin.runtime.db.transaction() as session:
        owner = session.scalar(select(Account.id).where(Account.telegram_id == OWNER))
    nodes = [{"type": "text", "text": "Новость"}]
    real = admin.console.real
    with Overlap(admin.runtime.db.engine, {"a": ("b",)}) as overlap:
        monkeypatch.setattr(BroadcastService, "_dto", overlap.after(BroadcastService._dto))

        def racer(name):
            async def call():
                return real.bot_broadcast_create(
                    owner, nodes, "Пример причины", confirmed=True, request_key="telegram:same"
                )

            return overlap.racer(name, call, after="a" if name == "b" else None)

        outcomes = race_sync(*(lambda r=racer(n): asyncio.run(r()) for n in "ab"))
    first, second = (outcome.unwrap() for outcome in outcomes)
    assert first["id"] == second["id"] and len(broadcasts(admin)) == 1


async def test_one_key_used_by_two_admins_at_once_is_a_conflict_not_a_crash(admin, monkeypatch):
    """Two admins with the same request key: «b» waits on the unique job key of «a» in
    Postgres (`Overlap`), then gets the identity conflict instead of an IntegrityError."""
    import asyncio

    from vless_shopbot_infrastructure.broadcasts import BroadcastService

    from ..races import Overlap, race_sync

    for uid in (OWNER, SECOND):
        await admin.feed(message("/start", uid))
    with admin.runtime.db.transaction() as session:
        ids = [
            session.scalar(select(Account.id).where(Account.telegram_id == uid))
            for uid in (OWNER, SECOND)
        ]
    nodes = [{"type": "text", "text": "Новость"}]
    real = admin.console.real
    with Overlap(admin.runtime.db.engine, {"a": ("b",)}) as overlap:
        monkeypatch.setattr(BroadcastService, "_dto", overlap.after(BroadcastService._dto))

        def racer(name, actor):
            async def call():
                return real.bot_broadcast_create(
                    actor, nodes, "Пример причины", confirmed=True, request_key="telegram:same"
                )

            return overlap.racer(name, call, after="a" if name == "b" else None)

        outcomes = race_sync(
            *(lambda r=racer(n, a): asyncio.run(r()) for n, a in zip("ab", ids, strict=True))
        )
    first, second = outcomes
    assert first.ok and isinstance(second.error, DomainError), second.error
    assert second.error.code == "broadcast_identity_conflict" and len(broadcasts(admin)) == 1
