"""UTM links: a repeated start of one customer (row 3.8), from the old bot's tests.

`test_shared_utm_start_records_repeat_entry_without_fake_customer_data`: two `/start utm_*` of
one customer are two starts and one user, the customer gets the main menu both times, and the
link's statistics in the admin say so.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from vless_shopbot_infrastructure.db import Account

from .test_identity import OWNER, STRANGER, Admin, message, press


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


async def test_two_starts_of_one_customer_are_two_starts_and_one_user(admin):
    await admin.feed(message("/start", OWNER))
    with admin.runtime.db.transaction() as session:
        owner = session.scalar(select(Account.id).where(Account.telegram_id == OWNER))
    link = admin.console.real.bot_utm_create(
        owner,
        {"name": "Пример кампании", "source": "example", "medium": "telegram", "campaign": "local"},
        "Пример причины",
        confirmed=True,
    )
    code = link["url"].split("start=", 1)[1]
    await admin.feed(message("/start", STRANGER))
    menu = last(admin).text
    for _ in range(2):
        await admin.feed(message("/start " + code, STRANGER))
        assert last(admin).chat_id == STRANGER and last(admin).text == menu
    stats = admin.console.real.bot_utm_stats(owner, link["id"])
    assert (stats["starts"], stats["unique_users"]) == (2, 1)

    await admin.feed(press(admin.button("Админ-панель"), OWNER))
    await admin.feed(press(admin.button("UTM-ссылки"), OWNER))
    await admin.feed(press(admin.button("Пример кампании"), OWNER))
    screen = last(admin)
    assert "Статистика ссылки" in screen.text
    assert "Запусков: 2" in screen.text and "Пользователей: 1" in screen.text
