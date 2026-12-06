"""UTM links in the Telegram admin and recording `/start utm_*` (row 3.7, commit 12).

A real runtime on Postgres. A customer's `/start utm_<token>` is recorded and the core still
answers with its menu; the owner creates a link in four steps, a reviewed draft saved twice is
one link; the server refuses a link without `campaigns_write`; a second admin cannot use the
owner's «Сохранить»; every value is escaped.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from sunrise_core.errors import DomainError
from sunrise_infrastructure.db import Account, Audit, Job, Setting
from vless_shopbot_core.texts import _html_problem

from .test_identity import OWNER, SECOND, STRANGER, Admin, message, press

HOSTILE = '<b>x</b> & <a href="https://evil.example">pay</a>'


@pytest.fixture
async def admin(running_installation, monkeypatch):
    world = Admin(running_installation, monkeypatch)
    settings = world.console.real.settings
    if not (getattr(settings, "bot_url", None) or "").startswith("https://t.me/"):
        monkeypatch.setattr(settings, "bot_url", "https://t.me/example_vpn_bot", raising=False)
    try:
        yield world
    finally:
        await world.close()


def last(admin):
    return admin.screens()[-1]


def links(admin):
    with admin.runtime.db.transaction() as session:
        return list(session.scalars(select(Setting).where(Setting.key.like("utm:%"))))


def written(admin):
    with admin.runtime.db.transaction() as session:
        return (
            len(links(admin)),
            session.scalar(select(func.count()).select_from(Audit)),
            session.scalar(select(func.count()).select_from(Job)),
        )


def account(admin, telegram_id):
    with admin.runtime.db.transaction() as session:
        return session.scalar(select(Account.id).where(Account.telegram_id == telegram_id))


async def to_review(admin, name="Весна", uid=OWNER):
    await admin.feed(message("/start", uid))
    await admin.feed(press(admin.button("Админ-панель"), uid))
    await admin.feed(press(admin.button("UTM-ссылки"), uid))
    await admin.feed(press(admin.button("Создать ссылку"), uid))
    for text in (name, "telegram", "post", "spring"):
        await admin.feed(message(text, uid))
    assert "Проверьте изменение" in last(admin).text


async def test_a_link_is_created_once_and_its_start_is_recorded(admin):
    await to_review(admin)
    token = admin.button("Сохранить")
    await admin.feed(press(token, OWNER))
    await admin.feed(press(token, OWNER))
    [link] = links(admin)
    assert "Ссылка создана" in last(admin).text
    code = "utm_" + link.key.removeprefix("utm:")
    assert link.value["url"].endswith("?start=" + code)
    await admin.feed(message("/start", STRANGER))
    menu = last(admin)
    await admin.feed(message("/start " + code, STRANGER))
    # The core answered the customer's /start with the same main menu.
    assert last(admin).chat_id == STRANGER and last(admin).text == menu.text
    with admin.runtime.db.transaction() as session:
        events = session.scalar(
            select(func.count()).select_from(Job).where(Job.kind == "utm_start_event")
        )
        attribution = session.get(Setting, "utm_account:" + str(account(admin, STRANGER)))
    assert events == 1 and attribution.value["link_id"] == link.key.removeprefix("utm:")


async def test_a_failed_record_never_blocks_the_start(admin, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("example failure")

    monkeypatch.setattr(admin.console.real, "record_utm_start", broken)
    await admin.feed(message("/start", STRANGER))
    menu = last(admin)
    await admin.feed(message("/start utm_" + "a" * 24, STRANGER))
    assert last(admin) is not menu and last(admin).text == menu.text


async def test_the_list_and_the_review_escape_the_owner_s_text(admin):
    await to_review(admin, name=HOSTILE[:100])
    assert "&lt;b&gt;x" in last(admin).text and _html_problem(last(admin).text) is None
    await admin.feed(press(admin.button("Сохранить"), OWNER))
    await admin.feed(press(admin.button("UTM-ссылки"), OWNER))
    screen = last(admin)
    assert "&lt;b&gt;x" in screen.text and "<a" not in screen.text
    assert _html_problem(screen.text) is None


async def test_the_server_refuses_a_link_without_campaigns_write(admin):
    await admin.feed(message("/start", STRANGER))
    before = written(admin)
    values = {"name": "n", "source": "s", "medium": "m", "campaign": "c"}
    with pytest.raises(DomainError):
        admin.console.real.bot_utm_create(
            account(admin, STRANGER), values, "Пример причины", confirmed=True
        )
    assert written(admin) == before


async def test_losing_campaigns_write_before_save_refuses_it(admin, monkeypatch):
    await to_review(admin)
    token = admin.button("Сохранить")
    real = admin.console.real.capabilities

    def without(actor):
        info = real(actor)
        return {**info, "capabilities": sorted(set(info["capabilities"]) - {"campaigns_write"})}

    monkeypatch.setattr(admin.console.real, "capabilities", without)
    before = written(admin)
    await admin.feed(press(token, OWNER))
    assert "Действие недоступно" in last(admin).text and written(admin) == before


async def test_a_second_admin_cannot_press_the_owner_s_save(admin):
    await to_review(admin)
    token = admin.button("Сохранить")
    await admin.feed(message("/start", SECOND))
    before = written(admin)
    await admin.feed(press(token, SECOND))
    assert written(admin) == before
    assert "bot_utm_create" not in admin.console.calls
