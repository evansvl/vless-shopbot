"""The user card in the Telegram admin: rules the old bot's tests held (row 3.8).

A real runtime on Postgres; `bot_user_detail` and `bot_user_invitees` answer the old tests'
DTOs (`test_admin_flow.py`, `test_service_v9.py` of the old bot), so the rules are about what the
card shows and where its buttons lead.
"""

from __future__ import annotations

import pytest

from shop_bot.standalone.telegram_admin.users import SECTIONS

from .test_identity import OWNER, Admin, message, press

TARGET = "9007199254740999"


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


def detail(admin, monkeypatch, result):
    """`bot_user_detail` answers `result(page)`; returns the pages asked, in order."""
    asked = []

    def fake(actor, target, page=1, limit=10):
        admin.console.real.authorize_admin(actor)
        asked.append((target, page))
        return result(page)

    monkeypatch.setattr(admin.console.real, "bot_user_detail", fake)
    return asked


async def open_card(admin, target=TARGET, uid=OWNER):
    """The card through the stable button of the owner's notices, as an alert opens it."""
    await admin.feed(message("/start", uid))
    await admin.feed(press(f"a:adm.user:{target}", uid))
    assert "Карточка пользователя" in last(admin).text
    return last(admin)


def section(items=(), total=0, page=1):
    return dict(items=list(items), total=total, page=page, page_size=5)


async def test_the_eleven_section_buttons_have_distinct_icons(admin, monkeypatch):
    """`test_user_detail_section_buttons_have_distinct_semantic_icons`."""
    detail(
        admin,
        monkeypatch,
        lambda page: dict(account=dict(id="9"), **{key: section() for key, _, _ in SECTIONS}),
    )
    screen = await open_card(admin, "9")
    titles = {title for _, title, _ in SECTIONS}
    shown = [b.text for b in buttons(screen) if b.text.split(" ", 1)[-1] in titles]
    assert len(shown) == 11
    icons = [text.split(" ", 1)[0] for text in shown]
    assert len(set(icons)) == 11, shown


async def test_section_pages_follow_the_selected_section_and_the_bonus_is_money(admin, monkeypatch):
    """`test_user_section_pagination_uses_largest_selected_section_and_safe_bonus_field`."""
    asked = detail(
        admin,
        monkeypatch,
        lambda page: dict(
            account=dict(id="9", telegram_id="999", bonus_balance="12.34"),
            payments=section(),
            subscriptions=section(
                [dict(id="s", name="Подписка", status="active")], total=8, page=page
            ),
            ledger=section(),
        ),
    )
    screen = await open_card(admin, "9")
    assert "Бонусы: 12,34 RUB" in screen.text
    # The summary pages by the biggest section.
    assert any("Следующая" in b.text for b in buttons(screen))
    await admin.feed(press(admin.button("Подписки"), OWNER))
    screen = last(admin)
    assert "Подписки\nID: s · Название: Подписка · Статус: active" in screen.text
    await admin.feed(press(admin.button("Следующая"), OWNER))
    assert asked[-1] == ("9", 2)
    screen = last(admin)
    assert "\nПодписки\n" in screen.text and "Бонусы: 12,34 RUB" in screen.text
    assert any("Предыдущая" in b.text for b in buttons(screen))
    assert not any("Следующая" in b.text for b in buttons(screen))


async def test_the_summary_is_compact_with_credit_aliases_totals_and_the_audit(admin, monkeypatch):
    """`test_user_summary_is_compact_and_exposes_safe_credit_identity_and_audit`."""
    detail(
        admin,
        monkeypatch,
        lambda page: dict(
            account=dict(
                id="9",
                telegram_id="999",
                bonus_balance="12.34",
                credit_available="120",
                credit_currency="EUR",
            ),
            identities=dict(
                email="admin@example.test", email_verified=True, aliases=["9007199254740999"]
            ),
            subscriptions=section(
                [dict(id=str(i), name="x" * 200, status="active") for i in range(5)], total=25
            ),
            audit=section(total=1),
        ),
    )
    screen = await open_card(admin, "9")
    body = screen.text
    assert "Денежные средства: 120,00 EUR" in body and "Прежние ID: 9007199254740999" in body
    assert "Подписки: 25" in body and "Журнал действий: 1" in body
    assert "x" * 80 not in body  # the summary lists no rows
    await admin.feed(press(admin.button("Журнал действий"), OWNER))
    assert "Журнал действий\nНет записей" in last(admin).text
    await admin.feed(press(admin.button("Подписки"), OWNER))
    assert "x" * 80 in last(admin).text and "x" * 81 not in last(admin).text  # values cut


async def test_the_summary_shows_inviter_referrals_moderation_and_the_invitees(admin, monkeypatch):
    """`test_user_summary_includes_referral_inviter_unlink_state_and_separate_invitees`."""
    detail(
        admin,
        monkeypatch,
        lambda page: dict(
            account=dict(
                id=TARGET, telegram_id="999", telegram_username="example_user", bonus_balance="1"
            ),
            inviter=dict(id="9007199254740998", telegram_username="example_inviter"),
            referral=dict(balance="25.50", earned_total="100.00", invited_total=4),
            active_subscriptions_total=2,
            moderation=dict(
                unlink_month=3,
                unlink_total=12,
                month="2026-10",
                current_warnings=1,
                total_warnings=3,
                unlink_blocked=True,
            ),
            subscriptions=section(total=4),
        ),
    )
    invitees = []

    def fake_invitees(actor, target, page=1, limit=10):
        admin.console.real.authorize_admin(actor)
        invitees.append(target)
        return dict(
            items=[dict(id="9007199254740900", telegram_username="example_friend")],
            total=1,
            page=1,
            page_size=10,
        )

    monkeypatch.setattr(admin.console.real, "bot_user_invitees", fake_invitees)
    body = (await open_card(admin)).text
    assert "Telegram: @example_user" in body and "Пригласил: @example_inviter" in body
    assert "Реферальный баланс: 25,50 RUB" in body and "Всего заработано: 100,00 RUB" in body
    assert "Приглашено: 4" in body and "Активные подписки: 2" in body
    assert "Отвязки за 2026-10 · МСК: 3" in body and "Отвязки за всё время: 12" in body
    assert "Предупреждения: 1/2 · всего: 3" in body
    assert "Отвязка устройств: заблокирована" in body
    await admin.feed(press(admin.button("Приглашённые"), OWNER))
    assert invitees == [TARGET]
    screen = last(admin)
    assert "Приглашённые пользователи" in screen.text
    assert "@example_friend · ID 9007199254740900" in screen.text
    assert any("@example_friend" in b.text for b in buttons(screen))
