"""Broadcasts in the Telegram admin (row 3.7, commit 11) [S], from the shipap bot.

The list, a broadcast card, start and stop with a confirmation, and a new broadcast: a text
with formatting, or a photo or an MP4 video with a caption, then a review with the number of
recipients, then «Сохранить». From the shipap bot's `admin_flow.py`: the `admin_broadcast*`
branches of `execute`, `broadcast_detail`, `upload_media`, `test_media`, `media_authorizer`.

Files go only through the media guard of the bot's `GuardedSession` (`bot.session.media`,
`shop_bot/standalone/media_guard.py`), which is not copied here: it allows one `getFile` and one
download of the file of the message being handled, within its size limits, and one send of a
registered file to the owner's own chat («Тест себе»). Its authorizer asks the server again
(`authorize_admin(actor, "broadcasts_write")`) at each step, as the old one did. Without the
guard (a bot without `GuardedSession`) a file is refused.

The draft lives in the conversation state; «Сохранить» carries a request key, so a reviewed
draft saved twice is one broadcast (`BroadcastService.create(request_key=)`).
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from vless_shopbot_core.conversations import Action, Expecting, OnAction
from vless_shopbot_core.errors import DomainError
from vless_shopbot_core.middleware import UpdateContext

from . import texts
from .content import telegram_content
from .host import AdminHost
from .render import Html, esc, nodes_html
from .render import field as line

LIST, DETAIL, COMPOSE, SAVE, TEST = (
    "adm.bc",
    "adm.bc.one",
    "adm.bc.new",
    "adm.bc.save",
    "adm.bc.test",
)
START, START_OK, STOP, STOP_OK = "adm.bc.start", "adm.bc.start.ok", "adm.bc.stop", "adm.bc.stop.ok"
INPUT = "adm.bc.in"
CAPABILITY = "broadcasts_write"
STATES = {
    "draft": ("Черновик", "Черновик"),
    "pending": ("В очереди доставки", "В очереди (локальная проверка)"),
    "running": ("Обработка очереди", "Локальная обработка"),
    "done": ("Уведомления поставлены в очередь", "Локальная проверка завершена"),
    "stopped": ("Остановлена", "Остановлена"),
    "blocked": ("Заблокирована", "Заблокирована"),
}


@dataclass
class UploadDraft:
    """The draft as the media guard checks it (the shape of the old `AdminDraft`)."""

    owner: str
    identifier: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    revision: int = 0
    kind: str = "broadcast"
    step: str = "fields"
    expires: float = field(default_factory=lambda: monotonic() + 60)
    fields: list = field(default_factory=lambda: [("nodes", "", "nodes")])


def _job(action: Action) -> str | None:
    job = action.data.get("job")
    return job if isinstance(job, str) and 1 <= len(job) <= 64 else None


def register(router: Router, console: Any) -> None:
    async def allowed(host: AdminHost, *, keep_input: bool = False) -> bool:
        if not keep_input:
            host.ctx.conversation.finish()
        if await host.allowed(CAPABILITY):
            return True
        await host.unavailable()
        return False

    def authorizer(host: AdminHost):
        async def authorize() -> bool:
            try:
                await host.call("authorize_admin", CAPABILITY)
            except DomainError:
                return False
            return True

        return authorize

    def guard(ctx: UpdateContext) -> Any:
        return getattr(getattr(ctx.bot, "session", None), "media", None)

    async def listing(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host):
            return
        page = action.data.get("page", 1)
        page = page if type(page) is int and 1 <= page <= 10_000 else 1
        result = await host.call("bot_broadcast_list", page=page, limit=8)
        rows = [[host.button("Создать рассылку", COMPOSE, icon="admin_promo_create")]]
        rows += [
            [host.button(f"Рассылка {item['id'][:8]}", DETAIL, icon="subscription", job=item["id"])]
            for item in result.get("items") or []
        ]
        nav = []
        if page > 1:
            nav.append(host.button(texts.PREVIOUS, LIST, icon="prev", page=page - 1))
        if page * 8 < int(result.get("total", 0)):
            nav.append(host.button(texts.NEXT, LIST, icon="next", page=page + 1))
        body = [esc("Аудитория определяется автоматически перед отправкой.")]
        await host.show("messages", "Рассылки", body, [*rows, nav])

    async def show_detail(host: AdminHost, job: str) -> None:
        result = await host.call("bot_broadcast_detail", job)
        durable = result.get("delivery") == "durable_notifications"
        state = STATES.get(result.get("state"), ("Неизвестен", "Неизвестен"))[0 if durable else 1]
        body = [
            line("Статус", state),
            line("Получателей", result.get("recipient_count", 0)),
            line(
                "Доставлено" if durable else "Локально обработано", result.get("delivered_count", 0)
            ),
            line("Ошибок", result.get("failed_count", 0)),
            esc(
                "Доставка через общую очередь уведомлений."
                if durable
                else "Реальная отправка не выполнялась."
            ),
        ]
        rows = [[host.button("Обновить результаты", DETAIL, icon="open", job=job)]]
        if result.get("state") == "draft":
            rows.append([host.button("Начать рассылку", START, style="primary", job=job)])
        if result.get("state") in {"pending", "running"}:
            rows.append([host.button("Остановить", STOP, style="danger", job=job)])
        await host.show("messages", "Рассылка", body, rows, back=LIST)

    async def detail(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host):
            return
        if (job := _job(action)) is None:
            await host.stale()
            return
        await show_detail(host, job)

    async def confirm(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host):
            return
        if (job := _job(action)) is None:
            await host.stale()
            return
        starting = action.name == START
        label = "Начать рассылку" if starting else "Остановить рассылку"
        button = host.button(
            "Сохранить",
            START_OK if starting else STOP_OK,
            icon="save",
            style="primary" if starting else "danger",
            job=job,
        )
        await host.show(
            "confirm_heading", "Проверьте изменение", [line("Действие", label)], [[button]]
        )

    async def run(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host):
            return
        if (job := _job(action)) is None:
            await host.stale()
            return
        method = "bot_broadcast_start" if action.name == START_OK else "bot_broadcast_stop"
        await host.call(method, job, texts.AUDIT_REASON, confirmed=True)
        await show_detail(host, job)

    # A new broadcast

    async def compose(query: CallbackQuery, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host):
            return
        media = guard(ctx)
        photo = f"{getattr(media, 'photo_bytes', 2_000_000):,}".replace(",", " ")
        video = f"{getattr(media, 'video_bytes', 8_000_000):,}".replace(",", " ")
        ctx.conversation.expect(INPUT)
        await host.show(
            "messages",
            "Рассылки",
            [
                esc(
                    "Отправьте текст рассылки с форматированием и premium-эмодзи либо фото или "
                    f"видео MP4 с подписью. Фото: до {photo} байт, видео: до {video} байт. "
                    "Один файл на рассылку."
                )
            ],
        )

    async def review(host: AdminHost, nodes: list, media: dict | None) -> None:
        extra = {"media": media} if media else {}
        preview = await host.call("bot_broadcast_preview", nodes, **extra)
        body: list[Html] = [line("Получателей рассылки", preview.get("recipient_count", 0))]
        if media:
            kind = "видео MP4" if media.get("mime") == "video/mp4" else "фото"
            body.append(line("Вложение", kind))
        body += [Html(""), nodes_html(nodes)]
        rows = [
            [
                host.button(
                    "Сохранить",
                    SAVE,
                    icon="save",
                    style="success",
                    nodes=nodes,
                    media=media,
                    key=secrets.token_urlsafe(16),
                )
            ]
        ]
        if getattr(getattr(console, "settings", None), "local_test", False):
            rows.insert(0, [host.button("Тест себе", TEST, nodes=nodes, media=media)])
        await host.show("confirm_heading", "Предпросмотр рассылки", body, rows, back=LIST)

    async def on_text(message: Message, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host, keep_input=True):
            return
        try:
            nodes = telegram_content(message)
        except ValueError as error:
            await host.show("error_heading", texts.CHECK_TITLE, [esc(error)])
            return
        ctx.conversation.finish()
        await review(host, nodes, None)

    async def on_media(message: Message, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host, keep_input=True):
            return
        media = guard(ctx)
        try:
            # The caption first, with the media limit of 1024 units and the title: a file that
            # cannot be saved is never downloaded or registered.
            nodes = telegram_content(message)
            if media is None:
                raise ValueError("Загрузка медиа для этого бота недоступна.")
            await host.call("bot_broadcast_caption", nodes)
            authorize = authorizer(host)
            async with media.authorized_upload_scope(
                ctx.bot,
                message,
                owner_id=str(host.actor),
                draft=UploadDraft(str(host.actor)),
                authorize=authorize,
            ) as scope:
                file = await ctx.bot.get_file(scope.file_id)
                content = await media.download_approved_file(ctx.bot, file)
                mime = scope.mime
            if not await authorize():
                raise PermissionError()
            reference = await host.call("register_media", [content], mime)
        except ValueError as error:
            await host.show("error_heading", texts.CHECK_TITLE, [esc(error)])
            return
        except PermissionError:
            await host.show(
                "error_heading",
                texts.CHECK_TITLE,
                [esc("Файл не связан с текущим разрешённым черновиком рассылки.")],
            )
            return
        ctx.conversation.finish()
        await review(host, nodes, reference)

    def draft_of(action: Action) -> tuple[list, dict | None] | None:
        nodes, media = action.data.get("nodes"), action.data.get("media")
        if not isinstance(nodes, list) or media is not None and not isinstance(media, dict):
            return None
        return list(nodes), dict(media) if media else None

    async def save(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        draft, key = draft_of(action), action.data.get("key")
        if not await allowed(host):
            return
        if draft is None or not isinstance(key, str):
            await host.stale()
            return
        nodes, media = draft
        result = await host.call(
            "bot_broadcast_create",
            nodes,
            texts.AUDIT_REASON,
            confirmed=True,
            request_key="telegram:" + key,
            **({"media": media} if media else {}),
        )
        await show_detail(host, result["id"])

    async def test(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        """«Тест себе» (local test only): the text, and the file through the guard's send scope."""
        host = AdminHost(ctx, console)
        draft = draft_of(action)
        if not await allowed(host):
            return
        if draft is None or not getattr(getattr(console, "settings", None), "local_test", False):
            await host.stale()
            return
        nodes, reference = draft
        extra = {"media": reference} if reference else {}
        await host.call("bot_broadcast_preview", nodes, **extra)
        if reference:
            media = guard(ctx)
            if media is None:
                await host.show(
                    "error_heading", texts.CHECK_TITLE, [esc("Предпросмотр медиа недоступен.")]
                )
                return
            authorize = authorizer(host)

            async def resolve(value):
                if not await authorize():
                    raise PermissionError("Черновик рассылки недоступен.")
                return await host.call("resolve_media", value)

            recipient = ctx.user.id if ctx.user else 0
            async with media.registered_asset_send_scope(
                ctx.bot, recipient, reference, resolve=resolve, authorize=authorize
            ) as local:
                if reference["mime"] == "video/mp4":
                    await ctx.bot.send_video(recipient, local)
                else:
                    await ctx.bot.send_photo(recipient, local)
        await ctx.send(nodes_html(nodes))

    callback = router.callback_query
    callback.register(listing, OnAction(LIST))
    callback.register(detail, OnAction(DETAIL))
    callback.register(confirm, OnAction(START, STOP))
    callback.register(run, OnAction(START_OK, STOP_OK))
    callback.register(compose, OnAction(COMPOSE))
    callback.register(save, OnAction(SAVE))
    callback.register(test, OnAction(TEST))
    router.message.register(on_text, Expecting(INPUT), F.text, ~F.text.startswith("/"))
    router.message.register(on_media, Expecting(INPUT), F.photo | F.video)
