"""Shared checks of a reviewed draft's «Сохранить» in the Telegram admin (row 3.7 review).

- `refused_after_losing`: the admin loses the capability between the review and the press,
  and the save is refused with nothing written (the save-time re-check, T2).
- `stale_for_second_admin`: another admin presses the owner's «Сохранить» token and gets the
  core's answer to a token it does not know, the main menu, with nothing written: tokens live
  in the presser's own conversation (T3).

"Nothing written" compares the row count of every table of the database.
"""

from __future__ import annotations

from sqlalchemy import text

from .test_identity import OWNER, SECOND, message, press


def snapshot(runtime) -> dict[str, int]:
    """Rows per table of the test database."""
    with runtime.db.transaction() as session:
        names = session.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
        ).scalars()
        return {
            name: session.execute(text(f'SELECT count(*) FROM "{name}"')).scalar_one()
            for name in sorted(names)
        }


def revoke(admin, monkeypatch, capability: str) -> None:
    """The admin's capabilities as the Telegram admin sees them, without `capability`."""
    real = admin.console.real.capabilities

    def without(actor):
        info = real(actor)
        return {**info, "capabilities": sorted(set(info["capabilities"]) - {capability})}

    monkeypatch.setattr(admin.console.real, "capabilities", without)


async def refused_after_losing(admin, monkeypatch, capability, token, method=None, uid=OWNER):
    revoke(admin, monkeypatch, capability)
    before, calls = snapshot(admin.runtime), len(admin.console.calls)
    await admin.feed(press(token, uid))
    screen = admin.screens()[-1]
    assert screen.chat_id == uid and "Действие недоступно" in screen.text
    assert snapshot(admin.runtime) == before
    assert method is None or method not in admin.console.calls[calls:]


async def stale_for_second_admin(admin, token, method=None):
    await admin.feed(message("/start", SECOND))
    menu = admin.screens()[-1].text
    before, calls = snapshot(admin.runtime), len(admin.console.calls)
    await admin.feed(press(token, SECOND))
    screen = admin.screens()[-1]
    assert screen.chat_id == SECOND and screen.text == menu
    assert snapshot(admin.runtime) == before
    assert method is None or method not in admin.console.calls[calls:]
