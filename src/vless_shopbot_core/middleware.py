"""Update context of the core and the middleware that builds it (plan 3.4, spec 8.2, 8.5).

On every update `ShopMiddleware` takes the bot from the event and asks the `ContextResolver`
for its shop. An unknown or switched-off bot gets no handler. For a known bot it reads the
settings (no cache: spec 8.2), touches the customer once, loads the conversation and hands
handlers an `UpdateContext` under the name `ctx`. Handlers keep nothing in memory between
updates and never hold `self.bot`.

Errors (spec 8.2, 8.5):

- a `DomainError` from a handler becomes the error screen built from the texts;
- `TemporaryFailure` and Telegram's network, server and flood errors (`ESCAPING`) are not
  caught: the webhook answers 500 and Telegram repeats the update, which is safe because port
  operations are idempotent;
- any other exception of a handler is permanent: a repeat would fail the same way. It is
  logged, the owner gets an `operations_attention` alert through `Outbox.to_owner` (one per bot,
  error type and place per hour), the user the generic error screen, and the update ends
  normally (the webhook answers 200);
- every error while the context is built (settings, customer, conversation state) escapes:
  that part only reads, and losing the update there could lose a payment.

Ban: a banned customer reaches only the `on_banned` hook (row 3.2 shows the screen), except
for Stars payment events: `successful_payment` and `refunded_payment` always reach their
handlers so money is recorded, and a `pre_checkout_query` of a banned customer is refused.
"""

from __future__ import annotations

import html
import logging
import re
import traceback
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

from aiogram import BaseMiddleware, Bot
from aiogram.dispatcher.event.bases import UNHANDLED
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import (
    CallbackQuery,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    PreCheckoutQuery,
    TelegramObject,
    Update,
    User,
)
from aiogram.types.update import UpdateTypeLookupError

from . import texts as catalog
from .conversations import MENU_TTL, Action, Conversation, stable_callback
from .errors import DomainError, NotFound, Stale, TemporaryFailure
from .models import (
    Button,
    Customer,
    LoadedSettings,
    MessageRef,
    OwnerEvent,
    ShopScope,
    TgUser,
)
from .ports import Backends, Clock
from .settings import ShopSettings
from .texts import Texts

__all__ = [
    "ESCAPING",
    "BannedHandler",
    "ContextMisuse",
    "ContextResolver",
    "ShopContext",
    "ShopMiddleware",
    "Texts",
    "UpdateContext",
    "error_text",
]

log = logging.getLogger(__name__)

_STEP = re.compile(r"[a-z0-9_]{1,32}")
# Updates about the user's membership: they come when the user blocks the bot, so they must
# not count as activity that clears `blocked_at` (spec 8.2).
_NOT_ACTIVITY = frozenset({"my_chat_member", "chat_member"})


@dataclass(frozen=True)
class ShopContext:
    """The shop a bot belongs to: its scope and ports. Settings are read per update."""

    scope: ShopScope
    backends: Backends


class ContextResolver(Protocol):
    """The shop of a bot; None for a bot the process must not serve (plan 3.4)."""

    async def __call__(self, bot: Bot) -> ShopContext | None: ...


ButtonStyle = Literal["primary", "success", "danger"] | None
"""Colour of an inline button (Bot API `style`)."""

BannedHandler = Callable[["UpdateContext"], Awaitable[None]]
"""Answers a banned customer instead of the screens (the ban screen is row 3.2)."""


@dataclass(eq=False)
class UpdateContext:
    """Everything a screen gets for one update; under the name `ctx` in handler arguments."""

    shop: ShopContext
    bot: Bot
    update: Update
    event: TelegramObject
    """The event inside the update: `Message`, `CallbackQuery`, `PreCheckoutQuery` and so on."""
    user: TgUser | None
    chat_id: int | None
    loaded: LoadedSettings
    customer: Customer | None
    """Touched once per update; None for updates without a user and for membership updates."""
    texts: Texts
    conversation: Conversation
    action: Action | None = None
    """The pressed button of a callback query, also passed to handlers as `action`."""
    strict: bool = False
    """Test mode: misuse of the context raises instead of logging a warning."""
    answered: bool = field(default=False, init=False)

    # Shop

    @property
    def scope(self) -> ShopScope:
        return self.shop.scope

    @property
    def backends(self) -> Backends:
        return self.shop.backends

    @property
    def settings(self) -> ShopSettings:
        return self.loaded.settings

    @property
    def clock(self) -> Clock:
        return self.shop.backends.clock

    def now(self) -> datetime:
        """Current time in UTC from the shop's clock."""
        return self.shop.backends.clock.now()

    def request_key(self, step: str | None = None) -> str:
        """`tg:<bot_id>:<update_id>`, with `:<step>` when one update calls a method twice.

        Ports treat (method, key) as unique: a repeated update with the same key changes
        nothing and gives the first result (`ports` module docstring, spec 8.5).
        """
        key = f"tg:{self.scope.bot_id}:{self.update.update_id}"
        if step is None:
            return key
        if not _STEP.fullmatch(step):
            raise ValueError(f"request key step {step!r} is not valid")
        return f"{key}:{step}"

    # Buttons

    def button(
        self,
        text: str,
        action: str,
        *,
        style: ButtonStyle = None,
        **data: Any,
    ) -> Button:
        """A menu button: its action and data stay in the conversation state (plan 3.4)."""
        return Button(
            text, callback_data=self.conversation.menu_callback(action, data), style=style
        )

    @staticmethod
    def stable_button(text: str, action: str, id: str, *, style: ButtonStyle = None) -> Button:
        """A button `a:<action>:<id>` that keeps working in an old message (plan 3.4)."""
        return Button(text, callback_data=stable_callback(action, id), style=style)

    @staticmethod
    def link_button(text: str, url: str, *, style: ButtonStyle = None) -> Button:
        return Button(text, url=url, style=style)

    @staticmethod
    def keyboard(rows: Sequence[Sequence[Button]]) -> InlineKeyboardMarkup | None:
        """Telegram inline keyboard from rows of `models.Button`; None without buttons."""
        built = [
            [
                InlineKeyboardButton(
                    text=button.text,
                    callback_data=button.callback_data,
                    url=button.url,
                    style=button.style,
                    copy_text=None
                    if button.copy_text is None
                    else CopyTextButton(text=button.copy_text),
                )
                for button in row
            ]
            for row in rows
            if row
        ]
        return InlineKeyboardMarkup(inline_keyboard=built) if built else None

    # Replies

    async def send(
        self, text: str, buttons: Sequence[Sequence[Button]] = (), *, preview: bool = False
    ) -> MessageRef:
        """Sends a new HTML message to the chat of the update."""
        chat_id = self.chat_id if self.chat_id is not None else self.user.id if self.user else None
        if chat_id is None:
            raise RuntimeError("this update has no chat to send a message to")
        message = await self.bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            reply_markup=self.keyboard(buttons),
            link_preview_options=LinkPreviewOptions(is_disabled=not preview),
        )
        return MessageRef(chat_id=message.chat.id, message_id=message.message_id)

    async def show(
        self, text: str, buttons: Sequence[Sequence[Button]] = (), *, preview: bool = False
    ) -> MessageRef:
        """Shows a screen: edits the message of the pressed button, otherwise sends a new one."""
        query = self.event if isinstance(self.event, CallbackQuery) else None
        if query is not None and isinstance(query.message, Message):
            ref = MessageRef(chat_id=query.message.chat.id, message_id=query.message.message_id)
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=ref.chat_id,
                    message_id=ref.message_id,
                    parse_mode="HTML",
                    reply_markup=self.keyboard(buttons),
                    link_preview_options=LinkPreviewOptions(is_disabled=not preview),
                )
                return ref
            except TelegramBadRequest as error:
                if "message is not modified" in error.message:
                    return ref
                # Too old, deleted or not a text message: a new message shows the screen.
        return await self.send(text, buttons, preview=preview)

    async def answer(self, text: str | None = None, *, alert: bool = False) -> None:
        """Answers the pressed button once; the middleware answers it if the screen did not."""
        if not isinstance(self.event, CallbackQuery):
            return
        if self.answered:
            if text is not None or alert:
                # The button filter already answered it: this text never reaches the user.
                message = "callback already answered; declare answers=True on the filter"
                if self.strict:
                    raise ContextMisuse(message)
                log.warning("operation=answer_callback result=lost reason=%s", message)
            return
        self.answered = True
        try:
            await self.bot.answer_callback_query(
                callback_query_id=self.event.id, text=text, show_alert=alert
            )
        except TelegramBadRequest as error:
            # Too old or already answered: the spinner is gone either way, and failing here
            # would make Telegram repeat an update that is already done.
            log.info("operation=answer_callback result=skipped reason=%s", error.message[:80])


def error_text(texts: Texts, error: DomainError | None) -> str:
    """The error screen: a title from the texts and the refusal of the port, or the generic text."""
    if error is None:
        return f"<b>{texts('error_title')}</b>\n\n{texts('error')}"
    if isinstance(error, Stale):
        return f"<b>{texts('stale_title')}</b>\n\n{texts('stale')}"
    title = texts("not_found_title" if isinstance(error, NotFound) else "error_title")
    body = catalog.html_escape(error.message) if error.message else texts("error")
    return f"<b>{title}</b>\n\n{body}"


class ContextMisuse(RuntimeError):
    """A screen used the context wrongly; raised only in strict (test) mode, never caught."""


class ShopMiddleware(BaseMiddleware):
    """Outer middleware on `update`: resolves the shop and builds `UpdateContext` (plan 3.4)."""

    def __init__(
        self,
        resolve: ContextResolver,
        *,
        menu_ttl: int = MENU_TTL,
        on_banned: BannedHandler | None = None,
        strict: bool = False,
    ):
        self.resolve = resolve
        self.menu_ttl = menu_ttl
        self.on_banned = on_banned
        self.strict = strict

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not isinstance(event, Update):
            return await handler(event, data)
        try:
            event.event_type
        except UpdateTypeLookupError:
            return None  # an update type newer than aiogram: skipped, as aiogram does
        bot: Bot = data["bot"]
        shop = await self.resolve(bot)
        if shop is None:
            log.info("operation=shop_update result=ignored reason=unknown_bot")
            return None
        chat = data.get("event_chat")
        sender: User | None = data.get("event_from_user")
        if chat is not None and chat.type != "private":
            return None  # the shop bot talks to its users in private chats only
        if sender is not None and sender.is_bot:
            return None
        if chat is not None and sender is not None and chat.id != sender.id:
            # A private chat is the sender's own: another chat is not this person's activity,
            # and a screen must not reach someone else (old private-chat check).
            return None
        # Building the context only reads (settings, customer, state): any error here escapes,
        # so the update is repeated rather than lost, a payment included.
        ctx = await self._context(shop, bot, event, data, sender, chat.id if chat else None)
        data["ctx"] = ctx
        data["action"] = ctx.action
        done = False
        try:
            result = await self._dispatch(ctx, handler, event, data)
            done = True
            return result
        except (*ESCAPING, ContextMisuse):
            raise
        except Exception as error:
            # A permanent error: a repeat of the update would fail the same way, so the update
            # ends here with an alert to the owner instead of a 500 (spec 8.2).
            await _alert(shop, event, error)
            if not isinstance(error, TelegramForbiddenError):
                await _quietly(ctx.answer())
                if isinstance(ctx.event, PreCheckoutQuery):
                    await _quietly(_decline(ctx, ctx.texts("error")))
                elif ctx.chat_id is not None:
                    await _quietly(ctx.send(error_text(ctx.texts, None)))
            return None
        finally:
            # Menu buttons may already be in a sent message: always kept. The awaited input is
            # kept only when the update is done, so a repeat starts from the same input.
            try:
                await ctx.conversation.save(keep_input=done)
            except Exception as error:
                # The update may be done already (a payment taken, a code applied): the error
                # escapes so Telegram repeats it, ports give the first result again. Only the
                # type is logged: the storage's error text may carry its address.
                log.warning(
                    "operation=conversation_save result=failed done=%s error_type=%s",
                    done,
                    type(error).__name__,
                )
                raise

    async def _dispatch(
        self,
        ctx: UpdateContext,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: Update,
        data: dict[str, Any],
    ) -> Any:
        if ctx.customer is not None and ctx.customer.banned and not _records_payment(event):
            if isinstance(ctx.event, PreCheckoutQuery):
                await _decline(ctx, _plain(ctx.texts("banned")))
                return None
            if self.on_banned is not None:
                await self.on_banned(ctx)
            await ctx.answer()
            return None
        try:
            result = await handler(event, data)
        except DomainError as error:
            await self._refuse(ctx, error)
            return None
        if result is UNHANDLED and isinstance(ctx.event, CallbackQuery):
            # An unknown, expired or foreign button, or one no screen handles any more.
            await ctx.answer()
            await ctx.send(error_text(ctx.texts, Stale()))
            return None
        if result is UNHANDLED and isinstance(ctx.event, PreCheckoutQuery):
            # Telegram waits 10 seconds for an answer; without a screen the payment is refused.
            await _decline(ctx, ctx.texts("error"))
            return None
        await ctx.answer()
        return result

    async def _context(
        self,
        shop: ShopContext,
        bot: Bot,
        update: Update,
        data: dict[str, Any],
        sender: User | None,
        chat_id: int | None,
    ) -> UpdateContext:
        backends, scope = shop.backends, shop.scope
        loaded = await backends.settings.load(scope)
        user = _tg_user(sender) if sender is not None else None
        customer = None
        if user is not None and update.event_type not in _NOT_ACTIVITY:
            customer = await backends.customers.touch(scope, user, _start_payload(update))
        conversation = Conversation(data.get("state"), backends.clock, ttl=self.menu_ttl)
        await conversation.load()
        event = update.event
        action = conversation.action_for(event.data) if isinstance(event, CallbackQuery) else None
        texts = Texts(loaded.settings.texts.overrides, {"brand": loaded.settings.brand.name})
        return UpdateContext(
            shop=shop,
            bot=bot,
            update=update,
            event=event,
            user=user,
            chat_id=chat_id,
            loaded=loaded,
            customer=customer,
            texts=texts,
            conversation=conversation,
            action=action,
            strict=self.strict,
        )

    @staticmethod
    async def _refuse(ctx: UpdateContext, error: DomainError) -> None:
        log.info("operation=shop_update result=refused code=%s", error.code)
        if isinstance(ctx.event, PreCheckoutQuery):
            await _decline(ctx, error.message)
            return
        await ctx.answer()
        if ctx.chat_id is not None or ctx.user is not None:
            await ctx.send(error_text(ctx.texts, error))


def _tg_user(user: User) -> TgUser:
    return TgUser(
        id=user.id,
        username=user.username,
        first_name=user.first_name,
        last_name=user.last_name,
        language_code=user.language_code,
    )


def _start_payload(update: Update) -> str | None:
    """`ref_<code>` and other payloads of `/start <payload>` (spec 8.3)."""
    message = update.message
    if message is None or not message.text:
        return None
    command, _, payload = message.text.partition(" ")
    if command.split("@", 1)[0] != "/start":
        return None
    return payload.strip() or None


ESCAPING: tuple[type[BaseException], ...] = (
    TemporaryFailure,
    TelegramNetworkError,
    TelegramServerError,
    TelegramRetryAfter,
)
"""Errors a repeat of the update can cure: they reach the webhook, which answers 500 (spec 8.5)."""

_TAG = re.compile(r"<[^>]+>")


def _records_payment(update: Update) -> bool:
    """A Stars payment that already happened: recorded even for a banned customer (spec 4.5)."""
    message = update.message
    return message is not None and (
        message.successful_payment is not None or message.refunded_payment is not None
    )


def _plain(text: str) -> str:
    return html.unescape(_TAG.sub("", text))


async def _decline(ctx: UpdateContext, reason: str) -> None:
    """Refuses a `pre_checkout_query`; Telegram shows the reason to the payer."""
    await ctx.bot.answer_pre_checkout_query(
        pre_checkout_query_id=ctx.event.id, ok=False, error_message=_plain(reason)[:200]
    )


async def _quietly(call: Awaitable[Any]) -> None:
    try:
        await call
    except TelegramAPIError as error:
        log.info("operation=shop_update error_screen=skipped error_type=%s", type(error).__name__)


async def _alert(shop: ShopContext, update: Update, error: Exception) -> None:
    """Logs a permanent error and tells the owner through the operations alert (spec 8.2).

    One alert per bot, error type and place of the error per hour: a bug hit by every update
    sends one message an hour, not one per update. The alert names the update that hit it first.
    """
    place = _place(error)
    log.error(
        "operation=shop_update result=failed bot=%s update=%s error_type=%s place=%s",
        shop.scope.bot_id,
        update.update_id,
        type(error).__name__,
        place,
        exc_info=error,
    )
    now = shop.backends.clock.now()
    hour = now.strftime("%Y%m%d%H")
    key = f"alert:{shop.scope.bot_id}:{type(error).__name__[:40]}:{place}:{hour}"
    event = OwnerEvent(
        kind="operations_attention",
        subject_id=f"update:{update.update_id}",
        details=(
            ("Что случилось", "Бот не смог обработать обновление Telegram"),
            ("Ошибка", type(error).__name__),
            ("Где", place),
            ("Впервые за этот час", now.strftime("%Y-%m-%d %H:%M UTC")),
        ),
    )
    try:
        await shop.backends.outbox.to_owner(shop.scope, event, key)
    except Exception as failure:
        log.error("operation=shop_update_alert result=failed error_type=%s", type(failure).__name__)


_LIBRARIES = ("aiogram", "asyncio", "pydantic")


def _place(error: BaseException) -> str:
    """`module.function` of the innermost frame outside aiogram: the handler or code it called."""
    place = "unknown"
    for frame in traceback.extract_tb(error.__traceback__):
        module = frame.filename.replace("\\", "/")
        if any(f"/{name}/" in module for name in _LIBRARIES):
            continue
        stem = module.rsplit("/", 1)[-1].removesuffix(".py")
        place = f"{stem}.{frame.name}"
    return re.sub(r"[^A-Za-z0-9_.]", "_", place)[-60:]
