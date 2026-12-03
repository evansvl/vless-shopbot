"""Section «Поддержка» of the core bot on the memory backend (row 3.6a, spec 8.7).

The flows take a `ScreenBackend`, so tests/standalone/screens/test_support_screens.py runs the
same ones on standalone Postgres. There is no snapshot of this section: support through the bot
is a new function of the spec (plan 10.14, exception 2).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from vless_shopbot_core.bot import SCREEN_MODULES, ScreenDeps, UpdateContext, support
from vless_shopbot_core.bot.menu import SUPPORT, MainMenu, MenuFacts
from vless_shopbot_core.middleware import Texts
from vless_shopbot_core.models import TICKET_BODY_LIMIT

from .screens.fixture import Fixture, MemoryScreens, ScreenBackend
from .screens.runner import (
    DATE,
    UID,
    World,
    _user,
    callback_update,
    message_update,
    open_world,
    record,
)

EXTRA = "https://t.me/example_vpn_help"
HEADING = "<b>💬 Поддержка</b>\n\n"
INTRO = "Напишите вопрос одним сообщением. Можно приложить фото или файл. Ответ придёт сюда."
NAV = [
    {"text": "⬅️ Назад", "callback": "main", "style": "danger"},
    {"text": "🏠 Главное меню", "callback": "main", "style": "danger"},
]
DONE = [[{"text": "🏠 Главное меню", "callback": "main", "style": "danger"}]]


def entry(router: Router, deps: ScreenDeps) -> None:
    """A stand-in menu: the registry's entries (only this row's here) and `contact_rows`."""

    @router.message(Command("start"))
    async def start(message: Message, ctx: UpdateContext) -> None:
        ctx.conversation.clear()
        menu = deps.menu.rows(ctx, MenuFacts(frozenset(), (), None))
        await ctx.send("Меню", [*menu, *support.contact_rows(ctx)])


SCREENS = [entry, support.register]


# Driving the bot


async def feed(world: World, update: dict[str, Any]) -> list[dict[str, Any]]:
    """Feeds one update; the Bot API calls it made, with menu buttons as their action names."""
    start = len(world.session.calls)
    await world.app.feed(world.bot, update)
    menu = await world.menu()
    calls = [record(world, method, menu) for method in world.session.calls[start:]]
    for call in calls:
        for row in call.get("keyboard") or []:
            for button in row:
                if "callback" in button:
                    button["callback"] = button["callback"].split(" <token")[0]
                    button.pop("data", None)
    return calls


async def send(world: World, text: str) -> list[dict[str, Any]]:
    return await feed(world, message_update(world, text))


async def send_media(world: World, **fields: Any) -> list[dict[str, Any]]:
    """A message with a photo, a file or a sticker instead of text."""
    message = {
        "message_id": world.session.last_message_id() + 1,
        "date": DATE,
        "chat": {"id": UID, "type": "private"},
        "from": _user(),
        **fields,
    }
    return await feed(world, {"update_id": next(world.update_ids), "message": message})


async def press(world: World, label: str) -> list[dict[str, Any]]:
    data, message_id = world.session.find(label)
    return await feed(world, callback_update(world, data, message_id))


async def stable(world: World, data: str) -> list[dict[str, Any]]:
    return await feed(world, callback_update(world, data, world.session.last_message_id()))


def photo(caption: str | None = None) -> dict[str, Any]:
    sizes = [
        {"file_id": "example-photo-small", "file_unique_id": "ps", "width": 90, "height": 90},
        {"file_id": "example-photo-large", "file_unique_id": "pl", "width": 900, "height": 900},
    ]
    return {"photo": sizes, **({"caption": caption} if caption else {})}


DOCUMENT = {"document": {"file_id": "example-file", "file_unique_id": "f1", "file_name": "log.txt"}}
STICKER = {
    "sticker": {
        "file_id": "example-sticker",
        "file_unique_id": "st",
        "type": "regular",
        "width": 512,
        "height": 512,
        "is_animated": False,
        "is_video": False,
    }
}


def screen(calls: list[dict[str, Any]], method: str = "send") -> dict[str, Any]:
    """The one message the update showed; the button answer is skipped."""
    shown = [call for call in calls if call["method"] in ("send", "edit")]
    assert len(shown) == 1, calls
    assert shown[0]["method"] == method, shown[0]
    assert shown[0]["parse_mode"] == "HTML"
    return shown[0]


async def tickets(world: World) -> list:
    return await world.harness.backends(world.scope).support_desk.tickets(
        world.scope, world.seeded.customer_id
    )


async def opened(backend: ScreenBackend, *, extra: str | None = None) -> World:
    """The snapshot shop with the section's screens; `extra` replaces the seeded extra contact."""
    # Support needs no subscriptions: the seed stays small and fast.
    world = await open_world(backend, Fixture(subscriptions=False), SCREENS)
    await world.harness.store_raw_setting(world.scope, "support.extra_contact", extra)
    return world


# Flows, shared with standalone


async def flow_section_from_the_menu(backend: ScreenBackend) -> None:
    world = await opened(backend, extra=EXTRA)
    try:
        menu = screen(await send(world, "/start"))
        assert menu["keyboard"] == [
            [{"text": "💬 Поддержка", "callback": "support"}],
            [{"text": "✍️ Написать в поддержку", "callback": "support"}],
            [{"text": "🔗 Другой способ связи", "url": EXTRA}],
        ]
        shown = screen(await press(world, "Поддержка"), "edit")
        assert shown["text"] == HEADING + INTRO
        assert shown["keyboard"] == [[{"text": "🔗 Другой способ связи", "url": EXTRA}], NAV]
        # The section waits: the next message opens a ticket.
        done = screen(await send(world, "Не подключается на телефоне"))
        assert done["text"] == HEADING + "Обращение #1 принято, ответ придёт сюда."
        assert done["keyboard"] == DONE
    finally:
        await world.close()


async def flow_messages_join_the_open_ticket(backend: ScreenBackend) -> None:
    world = await opened(backend)
    try:
        await send(world, "/start")
        shown = screen(await press(world, "Поддержка"), "edit")
        assert shown["keyboard"] == [NAV], "no extra contact without the setting"
        first = screen(await send_media(world, **photo("Ошибка на экране")))
        assert first["text"] == HEADING + "Обращение #1 принято, ответ придёт сюда."
        # Still waiting: a file without a caption and a text join the same ticket.
        second = screen(await send_media(world, **DOCUMENT))
        assert second["text"] == HEADING + "Сообщение добавлено в обращение #1."
        third = screen(await send(world, "Вот лог"))
        assert third["text"] == HEADING + "Сообщение добавлено в обращение #1."
        found = await tickets(world)
        assert [(t.seq, t.status) for t in found] == [(1, "open")]
        # The section names the open ticket.
        await send(world, "/start")
        again = screen(await press(world, "Поддержка"), "edit")
        assert again["text"] == (
            HEADING + INTRO + "\n\nОбращение #1 ждёт ответа. Новое сообщение попадёт в него."
        )
    finally:
        await world.close()


async def flow_answer_and_reply_button(backend: ScreenBackend) -> None:
    world = await opened(backend)
    try:
        await send(world, "/start")
        await press(world, "Поддержка")
        await send(world, "Не подключается")
        ticket = (await tickets(world))[0]
        await world.harness.answer_ticket(world.scope, ticket.id, "Обновите подписку.")
        # «Ответить» under the answer opens the section in a new message: the answer stays.
        reply = screen(await stable(world, "a:support"))
        assert reply["text"] == (
            HEADING + INTRO + "\n\nПо обращению #1 есть ответ. Новое сообщение попадёт в него."
        )
        added = screen(await send(world, "Не помогло"))
        assert added["text"] == HEADING + "Сообщение добавлено в обращение #1."
        assert [(t.id, t.status) for t in await tickets(world)] == [(ticket.id, "open")]
        # After the team closes it, a new message opens the next ticket.
        await world.harness.close_ticket(world.scope, ticket.id)
        await stable(world, "a:support")
        new = screen(await send(world, "Снова вопрос"))
        assert new["text"] == HEADING + "Обращение #2 принято, ответ придёт сюда."
        assert [(t.seq, t.status) for t in await tickets(world)] == [(2, "open"), (1, "closed")]
    finally:
        await world.close()


async def flow_unsupported_and_too_long(backend: ScreenBackend) -> None:
    world = await opened(backend)
    try:
        await stable(world, "a:support")
        sticker = screen(await send_media(world, **STICKER))
        assert sticker["text"] == HEADING + (
            "Пришлите текст, фото или файл. Подпись к фото и файлу необязательна."
        )
        assert sticker["keyboard"] == DONE
        long = screen(await send(world, "x" * (TICKET_BODY_LIMIT + 1)))
        assert long["text"] == HEADING + (
            "Сообщение длиннее 4000 символов. Сократите его или разделите на части."
        )
        assert await tickets(world) == []
        # The bot still waits after both refusals.
        done = screen(await send(world, "Теперь текстом"))
        assert done["text"] == HEADING + "Обращение #1 принято, ответ придёт сюда."
    finally:
        await world.close()


async def flow_limits(backend: ScreenBackend) -> None:
    world = await opened(backend)
    try:
        await stable(world, "a:support")
        for number in range(10):
            await send(world, f"Сообщение {number}")
        limited = screen(await send(world, "Одиннадцатое"))
        assert limited["text"] == HEADING + (
            "Сообщений слишком много. Подождите немного и напишите снова."
        )
        await world.harness.advance(timedelta(hours=1, minutes=1))
        # The awaited input lives 15 minutes: after an hour the section is opened again.
        await stable(world, "a:support")
        later = screen(await send(world, "Через час"))
        assert later["text"] == HEADING + "Сообщение добавлено в обращение #1."
        # Three new tickets a day: the fourth waits.
        for _ in range(2):
            current = next(t for t in await tickets(world) if t.status != "closed")
            await world.harness.close_ticket(world.scope, current.id)
            await send(world, "Новый вопрос")
        current = next(t for t in await tickets(world) if t.status != "closed")
        await world.harness.close_ticket(world.scope, current.id)
        fourth = screen(await send(world, "Четвёртый вопрос за сутки"))
        assert "Сообщений слишком много" in fourth["text"]
        assert len(await tickets(world)) == 3
    finally:
        await world.close()


async def flow_commands_and_other_text_are_not_taken(backend: ScreenBackend) -> None:
    world = await opened(backend)
    try:
        # Not waiting: a text is not a ticket.
        assert await send(world, "Просто текст") == []
        await stable(world, "a:support")
        # Waiting, but a command goes to its own screen.
        menu = screen(await send(world, "/start"))
        assert menu["text"] == "Меню"
        assert await tickets(world) == []
    finally:
        await world.close()


async def flow_repeated_update_is_one_message(backend: ScreenBackend) -> None:
    world = await opened(backend)
    try:
        await stable(world, "a:support")
        update = message_update(world, "Вопрос")
        first = screen(await feed(world, update))
        # Telegram repeats the update after a 500: the same answer, no second message.
        await stable(world, "a:support")
        second = screen(await feed(world, update))
        assert (
            first["text"] == second["text"] == HEADING + "Обращение #1 принято, ответ придёт сюда."
        )
        third = screen(await send(world, "Ещё"))
        assert third["text"] == HEADING + "Сообщение добавлено в обращение #1."
    finally:
        await world.close()


async def flow_payments_are_not_taken_while_waiting(backend: ScreenBackend) -> None:
    world = await opened(backend)
    try:
        await stable(world, "a:support")
        paid = {
            "currency": "XTR",
            "total_amount": 50,
            "invoice_payload": "example-payment",
            "telegram_payment_charge_id": "example-charge",
            "provider_payment_charge_id": "",
        }
        # No payment screen in this app: the update is simply not taken by support.
        assert await send_media(world, successful_payment=paid) == []
        assert await tickets(world) == []
    finally:
        await world.close()


FLOWS = [
    flow_section_from_the_menu,
    flow_messages_join_the_open_ticket,
    flow_answer_and_reply_button,
    flow_unsupported_and_too_long,
    flow_limits,
    flow_commands_and_other_text_are_not_taken,
    flow_repeated_update_is_one_message,
    flow_payments_are_not_taken_while_waiting,
]


@pytest.mark.parametrize("flow", FLOWS, ids=lambda flow: flow.__name__)
async def test_support_flow_on_memory(flow):
    backend = MemoryScreens()
    try:
        await flow(backend)
    finally:
        backend.close()


async def test_repeated_update_stores_the_message_once_on_memory():
    backend = MemoryScreens()
    world = await opened(backend)
    try:
        await stable(world, "a:support")
        update = message_update(world, "Вопрос")
        await feed(world, update)
        await feed(world, update)
        rows = backend.platform.state(world.scope).tickets
        assert [len(row.messages) for row in rows.values()] == [1]
    finally:
        await world.close()
        backend.close()


# Messages the implementations deliver


def test_answer_message_escapes_the_body_and_has_reply():
    texts = Texts({}, {"brand": "Example VPN"})
    message = support.answer_message(texts, 12, "Обновите <подписку> & приложение")
    assert message.text == (
        "<b>💬 Поддержка</b>\n\nОтвет по обращению #12:\n\n"
        "Обновите &lt;подписку&gt; &amp; приложение"
    )
    assert [[(b.text, b.callback_data) for b in row] for row in message.buttons] == [
        [("✍️ Ответить", "a:support")]
    ]


def test_answer_and_closed_messages_use_overrides():
    texts = Texts(
        {"ticket_answer": "Ответ #{n}", "button_ticket_reply": "Написать ответ"},
        {"brand": "Example VPN"},
    )
    answer = support.answer_message(texts, 3, "Готово")
    assert answer.text.endswith("Ответ #3\n\nГотово")
    assert answer.buttons[0][0].text == "✍️ Написать ответ"
    closed = support.closed_message(Texts({}, {"brand": "Example VPN"}), 3)
    assert closed.text == (
        "<b>💬 Поддержка</b>\n\nОбращение #3 закрыто. Если вопрос остался, напишите снова."
    )
    assert [[(b.text, b.callback_data) for b in row] for row in closed.buttons] == [
        [("✍️ Написать в поддержку", "a:support")]
    ]


def test_support_is_a_screen_module_and_always_in_the_menu():
    assert "support" in SCREEN_MODULES
    deps = ScreenDeps(menu=MainMenu())
    support.register(Router(), deps)
    assert [(entry.key, entry.order) for entry in deps.menu] == [("support", SUPPORT)]
