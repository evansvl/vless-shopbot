"""The admin menu and read-only sections (row 3.7, commit 8) over a real runtime on Postgres.

Statistics, the calendar, top referrers, products, settings and the bot's messages. Owner
questions Q3-Q5 are answered in `flow.DECISIONS`; the menu follows the capabilities.
"""

from __future__ import annotations

from datetime import date

import pytest
from aiogram.methods import AnswerCallbackQuery

from shop_bot.standalone.telegram_admin import flow
from vless_shopbot_core.texts import _html_problem
from vless_shopbot_infrastructure.db import Product

from .test_identity import OWNER, SECOND, Admin, message, press

HOSTILE = '<b>x</b> & <a href="https://evil.example">pay</a>'


@pytest.fixture
async def admin(running_installation, monkeypatch):
    world = Admin(running_installation, monkeypatch)
    try:
        yield world
    finally:
        await world.close()


async def open_menu(admin, uid=OWNER):
    await admin.feed(message("/start", uid))
    await admin.feed(press(admin.button("Админ-панель"), uid))
    return admin.screens()[-1]


def labels(screen):
    return [b.text for row in screen.reply_markup.inline_keyboard for b in row]


def urls(screen):
    return [b.url for row in screen.reply_markup.inline_keyboard for b in row if b.url]


async def open_section(admin, label, uid=OWNER):
    await admin.feed(press(admin.button(label), uid))
    return admin.screens()[-1]


async def test_the_owner_menu_has_the_sections_and_no_backups(admin):
    screen = await open_menu(admin)
    assert screen.text.startswith("<b>🛠 Админ-панель</b>")
    shown = labels(screen)
    for label in ("Статистика", "Топ рефералов", "Товары", "Настройки", "Сообщения бота"):
        assert any(label in text for text in shown), label
    assert not any("Резерв" in text for text in shown)  # Q3: no backups
    assert _html_problem(screen.text) is None


async def test_an_admin_without_settings_write_sees_no_owner_sections(admin, monkeypatch):
    real = admin.console.real.capabilities

    def as_admin(actor):
        info = real(actor)
        return {
            "staff_role": "admin",
            "capabilities": sorted(set(info["capabilities"]) - {"settings_write"}),
        }

    monkeypatch.setattr(admin.console.real, "capabilities", as_admin)
    screen = await open_menu(admin, SECOND)
    shown = labels(screen)
    assert "администратор" in screen.text
    assert any("Статистика" in t for t in shown)
    assert not any("Настройки" in t or "Сообщения бота" in t for t in shown)


async def test_the_decisions_switch_sections_in_one_place(admin, monkeypatch):
    monkeypatch.setattr(flow, "DECISIONS", flow.Decisions(settings_link=False, products_list=False))
    shown = labels(await open_menu(admin))
    assert not any("Настройки" in t or "Товары" in t for t in shown)
    assert any("Сообщения бота" in t for t in shown)


async def test_statistics_today_and_all_time_ask_the_console_for_moscow_dates(admin, monkeypatch):
    asked = []
    real = admin.console.real.bot_statistics

    def statistics(actor, start_date, end_date):
        asked.append((start_date, end_date))
        return real(actor, start_date=start_date, end_date=end_date)

    monkeypatch.setattr(admin.console.real, "bot_statistics", statistics)
    await open_menu(admin)
    screen = await open_section(admin, "Статистика")
    assert screen.text.startswith("<b>📊 Статистика продаж</b>")
    assert _html_problem(screen.text) is None
    await open_section(admin, "Всё время")
    today = asked[0][1]
    date.fromisoformat(today)
    assert asked == [(today, today), ("1900-01-01", today)]


async def test_a_period_picked_on_the_calendar_is_applied(admin, monkeypatch):
    asked = []
    real = admin.console.real.bot_statistics

    def statistics(actor, start_date, end_date):
        asked.append((start_date, end_date))
        return real(actor, start_date=start_date, end_date=end_date)

    monkeypatch.setattr(admin.console.real, "bot_statistics", statistics)
    await open_menu(admin)
    await open_section(admin, "Статистика")
    screen = await open_section(admin, "Указать свой период")
    assert "Укажите период" in screen.text
    assert not any("Применить" in t for t in labels(screen))
    await open_section(admin, "Пред. месяц")
    await open_section(admin, "3")
    screen = await open_section(admin, "1")  # backwards: the range is sorted
    assert "включительно" in screen.text
    screen = await open_section(admin, "Применить период")
    start, end = asked[-1]
    assert start.endswith("-01") and end.endswith("-03") and start[:7] == end[:7]
    assert start < asked[0][0]  # last month, before today
    assert screen.text.startswith("<b>📊 Статистика продаж</b>")


async def test_top_referrers_switch_the_metric(admin, monkeypatch):
    asked = []
    real = admin.console.real.bot_referrals

    def referrals(actor, metric, page, limit=20):
        asked.append((metric, page, limit))
        return real(actor, metric=metric, page=page, limit=limit)

    monkeypatch.setattr(admin.console.real, "bot_referrals", referrals)
    await open_menu(admin)
    screen = await open_section(admin, "Топ рефералов")
    assert "Топ-20 рефералов" in screen.text
    await open_section(admin, "По приглашённым")
    assert asked == [("rewards", 1, 20), ("invited", 1, 20)]


async def test_products_are_a_read_only_list_with_escaped_names_and_a_tariffs_link(admin):
    with admin.runtime.db.transaction() as session:
        session.add(
            Product(
                id="example-hostile",
                code="example-hostile",
                name=HOSTILE,
                tier_level=0,
                price=150,
                currency="RUB",
                included_devices=1,
                internal_squad_uuid="00000000-0000-4000-8000-00000000c001",
            )
        )
    await open_menu(admin)
    screen = await open_section(admin, "Товары")
    assert "&lt;b&gt;x&lt;/b&gt;" in screen.text and "<a" not in screen.text
    assert "150,00 RUB" in screen.text
    assert _html_problem(screen.text) is None
    assert urls(screen) == ["https://shop.example/tariffs"]


async def test_settings_and_messages_are_links_to_the_web_panel(admin):
    await open_menu(admin)
    assert urls(await open_section(admin, "Настройки")) == ["https://shop.example/settings"]
    await open_section(admin, "Назад")
    assert urls(await open_section(admin, "Сообщения бота")) == ["https://shop.example/messages"]


async def test_a_section_without_its_capability_shows_unavailable(admin, monkeypatch):
    await open_menu(admin)
    token = admin.button("Настройки")
    real = admin.console.real.capabilities

    def without(actor):
        info = real(actor)
        return {**info, "capabilities": sorted(set(info["capabilities"]) - {"settings_write"})}

    monkeypatch.setattr(admin.console.real, "capabilities", without)
    await admin.feed(press(token, OWNER))
    screen = admin.screens()[-1]
    assert "Действие недоступно" in screen.text and not urls(screen)
    assert not [
        c for c in admin.session.calls if isinstance(c, AnswerCallbackQuery) and c.show_alert
    ]


def test_web_base_refuses_unsafe_urls():
    assert flow.web_base("https://shop.example/") == "https://shop.example"
    assert flow.web_base("http://shop.example") is None
    assert flow.web_base("javascript:alert(1)") is None
    assert flow.web_base("https://shop.example/?x=1") is None
    assert flow.web_base(None) is None
