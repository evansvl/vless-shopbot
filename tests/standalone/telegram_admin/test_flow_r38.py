"""The admin menu, statistics, top referrers and products: rules the old bot's tests held (row 3.8).

A real runtime on Postgres; the console's answers are the old tests' DTOs where the rule is about
how the admin shows them (`test_admin_flow.py`, `test_instance_brand.py`, `test_service_v9.py`
of the old bot).
"""

from __future__ import annotations

import pytest

from shop_bot.standalone.telegram_admin.texts import ICONS
from vless_shopbot_core.texts import _html_problem

from .test_identity import OWNER, Admin, message, press

MONEY = [{"currency": "RUB", "gross": "100.00", "actual_net": "90.00", "unknown_fee_count": 1}]
STATISTICS = dict(
    period=dict(start_date="2026-10-01", end_date="2026-10-08", timezone="Europe/Moscow"),
    period_money=MONEY,
    today_money=MONEY,
    all_time_money=MONEY,
    purchase_count=2,
    telegram_users=3,
    recurring_users=1,
    popular_products=[dict(name="Обычный", count=2, percent="100")],
    payment_methods=[dict(method="card", count=1)],
    unknown_method_count=1,
)
"""The old fake console's statistics (`tests/port_reference/test_admin_flow.py`)."""


@pytest.fixture
async def admin(running_installation, monkeypatch):
    world = Admin(running_installation, monkeypatch)
    try:
        yield world
    finally:
        await world.close()


def last(admin):
    return admin.screens()[-1]


def buttons(screen):
    return [b for row in screen.reply_markup.inline_keyboard for b in row]


async def open_menu(admin, uid=OWNER):
    await admin.feed(message("/start", uid))
    await admin.feed(press(admin.button("Админ-панель"), uid))
    return last(admin)


async def open_section(admin, label, uid=OWNER):
    await admin.feed(press(admin.button(label), uid))
    return last(admin)


def answer(admin, monkeypatch, method, result):
    """`BotAdmin.<method>` answers `result` (a dict or a callable of the call's arguments)."""
    real = getattr(admin.console.real, method)

    def fake(actor, *args, **kwargs):
        real(actor, *args, **kwargs)  # the server's own permission check still runs
        return result(*args, **kwargs) if callable(result) else result

    monkeypatch.setattr(admin.console.real, method, fake)


# Statistics


async def test_statistics_name_unknown_fees_and_methods_without_fabricating_profit(
    admin, monkeypatch
):
    """`test_statistics_names_unknown_fees_without_fabricating_profit`."""
    answer(admin, monkeypatch, "bot_statistics", STATISTICS)
    await open_menu(admin)
    screen = await open_section(admin, "Статистика")
    body = screen.text
    assert "Сегодня" in body and "За всё время" in body and "После эквайринга" in body
    assert "Комиссия неизвестна: 1" in body and "Не определён: 1" in body
    assert "Поступления: 100,00 RUB" in body and "Обычный: 2 · 100%" in body
    assert "прибыль" not in body.lower()
    assert _html_problem(body) is None


async def test_statistics_title_shows_the_server_period_in_russian_dates_and_leads_to_referrals(
    admin, monkeypatch
):
    """`test_statistics_sales_title_server_period_russian_dates_and_referral_navigation`.

    The period is the server's, not the one asked; the old long dash is a plain one now (owner,
    30.11.2026)."""
    answer(admin, monkeypatch, "bot_statistics", STATISTICS)
    await open_menu(admin)
    screen = await open_section(admin, "Статистика")
    assert screen.text.startswith("<b>📊 Статистика продаж</b>")
    assert "01.10.2026 - 08.10.2026 · МСК" in screen.text
    labels = [b.text for b in buttons(screen)]
    assert any("Топ рефералов" in label for label in labels)
    icons = [label.split(" ", 1)[0] for label in labels]
    assert len(icons) == len(set(icons)), labels
    await open_section(admin, "Топ рефералов")
    assert "Топ-20 рефералов" in last(admin).text


async def test_statistics_show_the_method_label_server_percents_and_an_unknown_net(
    admin, monkeypatch
):
    """`test_statistics_uses_actual_dto_method_percent_and_unknown_net`."""
    answer(
        admin,
        monkeypatch,
        "bot_statistics",
        dict(
            period_money=[
                dict(
                    currency="RUB",
                    gross="100",
                    actual_net=None,
                    actual_net_count=0,
                    unknown_fee_count=2,
                )
            ],
            today_money=[],
            all_time_money=[],
            purchase_count=4,
            popular_products=[dict(name="Универсальный", count=4, percent="100.00")],
            payment_methods=[dict(method="platega", count=3, percent="75.00", denominator=4)],
            unknown_method_count=1,
        ),
    )
    await open_menu(admin)
    await open_section(admin, "Статистика")
    body = last(admin).text
    assert "Platega: 3 · 75.00%" in body
    assert "Универсальный: 4 · 100.00%" in body
    assert "После эквайринга (известные комиссии): неизвестно" in body
    assert "Комиссия неизвестна: 2" in body
    assert "Нет платежей" in body  # today and all time have no rows


# Top referrers


async def test_referral_sort_controls_have_distinct_icons_and_name_the_rewards(admin, monkeypatch):
    """`test_referral_sort_controls_have_distinct_semantic_icons`."""
    answer(admin, monkeypatch, "bot_referrals", dict(items=[], total=0, page=1, page_size=20))
    await open_menu(admin)
    screen = await open_section(admin, "Топ рефералов")
    assert "Начисленные вознаграждения" in screen.text and "15%" not in screen.text
    sort = {b.text for b in buttons(screen) if b.text.endswith(("вознаграждениям", "приглашённым"))}
    assert sort == {
        f"{ICONS['referral_reward']} По вознаграждениям",
        f"{ICONS['referral_count']} По приглашённым",
    }
    assert ICONS["referral_reward"] != ICONS["referral_count"]


# Products and pages


PRODUCTS = {"items": [dict(id=f"p{i}", name=f"Тариф {i}") for i in range(31)], "total": 31}


async def test_every_product_of_a_long_catalog_is_reachable_by_pages(admin, monkeypatch):
    """`test_product_catalog_pagination_keeps_every_product_reachable`: pages of 20."""
    answer(admin, monkeypatch, "bot_products", PRODUCTS)
    await open_menu(admin)
    screen = await open_section(admin, "Товары")
    assert "Товаров: 31" in screen.text
    assert "Тариф 19 ·" in screen.text and "Тариф 20 ·" not in screen.text
    assert not any("Предыдущая" in b.text for b in buttons(screen))
    screen = await open_section(admin, "Следующая")
    assert "Тариф 20 ·" in screen.text and "Тариф 30 ·" in screen.text
    assert "Тариф 19 ·" not in screen.text
    assert not any("Следующая" in b.text for b in buttons(screen))


async def test_previous_and_next_share_one_row(admin, monkeypatch):
    """`test_compact_pagination_keeps_both_directions_on_one_row`."""
    many = {"items": [dict(id=f"p{i}", name=f"Тариф {i}") for i in range(50)], "total": 50}
    answer(admin, monkeypatch, "bot_products", many)
    await open_menu(admin)
    await open_section(admin, "Товары")
    screen = await open_section(admin, "Следующая")
    rows = screen.reply_markup.inline_keyboard
    directions = [
        row for row in rows if any("Предыдущая" in b.text or "Следующая" in b.text for b in row)
    ]
    assert len(directions) == 1 and [b.text for b in directions[0]] == [
        f"{ICONS['prev']} Предыдущая",
        f"{ICONS['next']} Следующая",
    ]


# The brand


async def test_the_admin_menu_names_the_configured_brand(admin):
    """`test_admin_console_uses_same_configured_brand`: «<brand> · управление»."""
    from shop_bot.db.settings import update_setting

    update_setting("service_name", "Новый магазин")
    screen = await open_menu(admin)
    assert "Новый магазин · управление" in screen.text
    assert "sunrise" not in screen.text.casefold()
