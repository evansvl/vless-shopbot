"""The `start.staff` option of the core (row 3.7): staff pass the channel gate, the menu knows.

The option is `Callable[[UpdateContext], Awaitable[bool]]`; standalone passes whether the user is
in `install.telegram.admin_ids`. Absent, nobody is staff, as before.
"""

from __future__ import annotations

from aiogram.methods import GetChatMember

from core.test_start import CHANNEL, MENU_TITLE, UID, World
from vless_shopbot_core.bot import start
from vless_shopbot_core.bot.menu import MenuEntry


def staff_menu(seen):
    """A screen module whose menu entry records the facts and shows a button for staff."""

    def register(router, deps):
        def button(ctx, facts):
            seen.append(facts.staff)
            return ctx.button("Админ-панель", "admin") if facts.staff else None

        deps.menu.add(MenuEntry("admin", 100, button))

    return register


def world(asked, answer, seen=None, settings=CHANNEL):
    async def staff(ctx):
        asked.append(ctx.user.id)
        return answer

    screens = [start.register, staff_menu([] if seen is None else seen)]
    return World(settings=settings, screens=screens, options={"start.staff": staff})


async def test_staff_skip_the_channel_check_and_see_their_menu_entry():
    asked, seen = [], []
    w = world(asked, True, seen)
    w.session.member = "left"
    await w.send("/start")
    assert w.session.last().text.startswith(MENU_TITLE)
    assert not any(isinstance(c, GetChatMember) for c in w.session.calls)
    assert w.session.labels()[-1][-1] == "Админ-панель"
    assert set(asked) == {UID} and seen[-1] is True


async def test_others_are_checked_and_see_no_staff_entry():
    asked, seen = [], []
    w = world(asked, False, seen)
    w.session.member = "left"
    await w.send("/start")
    assert w.session.last().text.startswith("<b>📢 Подписка на канал</b>")
    w.session.member = "member"
    await w.send("/start")
    assert w.session.last().text.startswith(MENU_TITLE)
    assert "Админ-панель" not in sum(w.session.labels(), [])
    assert seen and set(seen) == {False}


async def test_the_gate_asks_only_when_the_channel_is_required():
    asked = []
    w = world(asked, True, settings=None)
    await w.send("/start")
    assert w.session.last().text.startswith(MENU_TITLE)
    # The menu asked once per screen; the gate did not ask without a required channel.
    shown = len([c for c in w.session.screens() if c.text.startswith(MENU_TITLE)])
    assert len(asked) == shown


async def test_without_the_option_nobody_is_staff():
    seen = []
    w = World(screens=[start.register, staff_menu(seen)])
    await w.send("/start")
    assert seen and set(seen) == {False}
