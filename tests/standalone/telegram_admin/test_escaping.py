"""Every view of the Telegram admin escapes the data it shows (row 3.7 review, T4).

Each view gets server results whose every string is hostile HTML: tariff names, payment
methods, usernames, invitees, top referrers, statistics labels, promo codes, broadcasts and
UTM links. The screen must keep the hostile text literally and stay valid Telegram HTML. The
views built from real rows are covered next to their sections too (`test_users.py`,
`test_tickets.py`, `test_utm.py`).
"""

from __future__ import annotations

import pytest

from vless_shopbot_core.texts import _html_problem

from .test_identity import OWNER, STRANGER, Admin, message, press

H = '<b>x</b> & <a href="https://evil.example">pay</a>'
PAGE = {"page": 1, "total": 1, "page_size": 20}

STATISTICS = {
    "period": {},
    "today_money": [{"gross": "10", "currency": "RUB", "actual_net": "9", "unknown_fee_count": 0}],
    "purchase_count": 1,
    "telegram_users": 1,
    "recurring_users": 0,
    "payment_methods": [{"method": H, "count": 1, "percent": 100}],
    "popular_products": [{"name": H, "product_id": H, "count": 1, "percent": 100}],
}
CASES = {
    "statistics": ({"bot_statistics": STATISTICS}, [("press", "Статистика")]),
    "referrals": (
        {"bot_referrals": {"items": [{"email": H, "rewards": "1", "invited_users": 2}], **PAGE}},
        [("press", "Топ рефералов")],
    ),
    "products": (
        {"bot_products": {"items": [{"id": H, "name": H, "price": "1", "currency": "RUB"}]}},
        [("press", "Товары")],
    ),
    "user search": (
        {"bot_users_search": {"items": [{"id": 5, "telegram_username": H}], **PAGE}},
        [("press", "Пользователи"), ("text", H)],
    ),
    "invitees": (
        {
            "bot_user_invitees": {
                "items": [{"id": 6, "telegram_username": H, "email": H}],
                **PAGE,
            }
        },
        [
            ("press", "Пользователи"),
            ("text", str(STRANGER)),
            ("press", str(STRANGER)),
            ("press", "Приглашённые"),
        ],
    ),
    "promo list and detail": (
        {"admin.bot_promos": [{"code": H, "reward_type": "percent", "percent": "10"}]},
        [("press", "Промокоды"), ("press", "<b>x")],
    ),
    "broadcast detail": (
        {
            "bot_broadcast_list": {"items": [{"id": "0123456789abcdef"}], **PAGE},
            "bot_broadcast_detail": {"state": H, "recipient_count": H, "title": H, "text": H},
        },
        [("press", "Рассылки"), ("press", "Рассылка 01234567")],
    ),
    "utm list": (
        {"bot_utm_list": {"items": [{"id": "link1", "name": H, "url": H, "website_url": H}]}},
        [("press", "UTM-ссылки")],
    ),
    "utm stats": (
        {
            "bot_utm_list": {"items": [{"id": "link1", "name": "Весна"}]},
            "bot_utm_stats": {
                "starts": H,
                "gross": [{"amount": "1", "currency": H}],
                "website_visits": H,
            },
        },
        [("press", "UTM-ссылки"), ("press", "Весна")],
    ),
}


@pytest.fixture
async def admin(running_installation, monkeypatch):
    world = Admin(running_installation, monkeypatch)
    try:
        yield world
    finally:
        await world.close()


@pytest.mark.parametrize("case", list(CASES))
async def test_every_view_shows_hostile_data_literally(admin, monkeypatch, case):
    results, steps = CASES[case]
    for name, result in results.items():
        owner, _, method = name.rpartition(".")
        target = admin.runtime.admin if owner == "admin" else admin.console.real
        monkeypatch.setattr(target, method, lambda *a, _result=result, **k: _result)
    await admin.feed(message("/start", STRANGER))
    await admin.feed(message("/start", OWNER))
    await admin.feed(press(admin.button("Админ-панель"), OWNER))
    for kind, value in steps:
        if kind == "press":
            await admin.feed(press(admin.button(value), OWNER))
        else:
            await admin.feed(message(value, OWNER))
    screen = admin.screens()[-1]
    assert screen.chat_id == OWNER and "Действие не выполнено" not in screen.text
    assert "&lt;b&gt;x&lt;/b&gt;" in screen.text, screen.text
    assert "<b>x" not in screen.text and "<a" not in screen.text
    assert _html_problem(screen.text) is None
