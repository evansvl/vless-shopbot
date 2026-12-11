"""Promo codes in the Telegram admin: rules the old bot's tests held (row 3.8) [M].

A real runtime on Postgres. From `test_polished_flow.py` and `test_promo_admin_management.py`
of the old bot: «Без лимита» saves no total limit, one use per account, with the audit reason;
an older «Сохранить» creates only the draft it showed; a stray message keeps the draft's buttons
usable; the list and the card show usage, reserves and unlimited codes as the old bot did, and
pages keep every code reachable; a delete warns that history stays and deletes once.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from vless_shopbot_infrastructure.db import Account, Audit, Product

from .test_identity import OWNER, Admin, message, press

pytestmark = pytest.mark.money


@pytest.fixture
async def admin(running_installation, monkeypatch):
    world = Admin(running_installation, monkeypatch)
    world.admin_calls = []
    backend = running_installation.admin
    for name in ("bot_promos", "create_bot_promo", "delete_bot_promo"):
        real = getattr(backend, name)

        def recorded(*args, _real=real, _name=name, **kwargs):
            world.admin_calls.append(_name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(backend, name, recorded)
    with world.runtime.db.transaction() as session:
        session.add(
            Product(
                id="example-promo",
                code="example-promo",
                name="Промо-тариф",
                tier_level=0,
                price=150,
                currency="RUB",
                included_devices=1,
                internal_squad_uuid="00000000-0000-4000-8000-00000000c004",
            )
        )
    try:
        yield world
    finally:
        await world.close()


def last(admin):
    return admin.screens()[-1]


def labels(screen):
    return [b.text for row in screen.reply_markup.inline_keyboard for b in row]


def owner_account(admin):
    with admin.runtime.db.transaction() as session:
        return session.scalar(select(Account.id).where(Account.telegram_id == OWNER))


def promos(admin):
    return {p["code"]: p for p in admin.runtime.admin.bot_promos(owner_account(admin))}


def listed(admin, monkeypatch, items):
    """`Admin.bot_promos` answers `items`, as the server's list of promo codes."""
    monkeypatch.setattr(admin.runtime.admin, "bot_promos", lambda actor: [dict(i) for i in items])


async def open_promos(admin):
    await admin.feed(message("/start", OWNER))
    await admin.feed(press(admin.button("Админ-панель"), OWNER))
    await admin.feed(press(admin.button("Промокоды"), OWNER))
    return last(admin)


async def to_review(admin, code, value="50", audience="Все клиенты", stray=None, again=False):
    """A fixed-ruble draft up to its review; `stray` sends a stray text at that stage.

    `again` starts from the «Создать промокод» already shown, as the old test's second draft
    did (`admin_promo_create`)."""
    if not again:
        await open_promos(admin)
    await admin.feed(press(admin.button("Создать промокод"), OWNER))
    await admin.feed(message(code, OWNER))
    kind = admin.button("Скидка в рублях")
    if stray == "type":
        await admin.feed(message("Случайное сообщение", OWNER))
    await admin.feed(press(kind, OWNER))
    assert "Введите сумму скидки в рублях" in last(admin).text
    await admin.feed(message(value, OWNER))
    await admin.feed(press(admin.button(audience), OWNER))
    await admin.feed(press(admin.button("Без лимита"), OWNER))
    save = admin.button("Сохранить промокод")
    if stray == "review":
        await admin.feed(message("Случайное сообщение", OWNER))
    return save


async def test_without_a_limit_the_review_comes_first_and_the_save_is_audited(admin):
    """`test_admin_promo_wizard_infinity_requires_review_and_audited_shared_save`."""
    save = await to_review(admin, "NEWYEAR", "120,50", "Только новые")
    screen = last(admin)
    assert "Награда: Скидка 120,50 ₽" in screen.text and "Один раз на аккаунт" in screen.text
    assert "Всего активаций: без лимита" in screen.text
    assert "Причина" not in screen.text and "причину" not in screen.text
    assert "NEWYEAR" not in promos(admin) and "create_bot_promo" not in admin.admin_calls
    await admin.feed(press(save, OWNER))
    assert "Промокод сохранён" in last(admin).text
    saved = promos(admin)["NEWYEAR"]
    assert saved["amount_rub"] == "120.50" and saved["audience"] == "first_purchase"
    assert saved["total_limit"] is None and saved.get("per_account_limit", 1) == 1
    with admin.runtime.db.transaction() as session:
        reasons = session.scalars(select(Audit.reason).where(Audit.target == "NEWYEAR")).all()
    assert reasons == ["Создание промокода NEWYEAR через Telegram"]


async def test_an_older_save_creates_only_the_draft_it_showed(admin):
    """`test_stale_admin_save_cannot_save_a_different_current_draft`.

    The old bot's older «Сохранить» saved nothing; the bot now only creates, so it creates the
    draft it showed (promos.py), never the newer one."""
    old = await to_review(admin, "FIRST", "50")
    current = await to_review(admin, "SECOND", "70", again=True)
    await admin.feed(press(old, OWNER))
    saved = promos(admin)
    assert list(saved) == ["FIRST"] and saved["FIRST"]["amount_rub"] == "50.00"
    await admin.feed(press(current, OWNER))
    saved = promos(admin)
    assert sorted(saved) == ["FIRST", "SECOND"] and saved["SECOND"]["amount_rub"] == "70.00"
    assert saved["FIRST"]["amount_rub"] == "50.00"


@pytest.mark.parametrize("stage", ["type", "review"])
async def test_a_stray_message_keeps_the_draft_buttons_usable(admin, stage):
    """`test_stray_text_keeps_current_draft_buttons_usable`."""
    save = await to_review(admin, "STRAY", stray=stage)
    await admin.feed(press(save, OWNER))
    assert "Промокод сохранён" in last(admin).text
    assert list(promos(admin)) == ["STRAY"]


GIFT = dict(
    code="GIFT",
    enabled=True,
    reward_type="percent",
    percent="10",
    total_limit=20,
    redeemed_count=7,
    activated_users=5,
    remaining_uses=13,
    per_account_limit=1,
)


async def test_the_list_is_compact_and_the_card_shows_accurate_usage(admin, monkeypatch):
    """`test_promo_list_is_compact_and_detail_shows_accurate_usage`."""
    listed(admin, monkeypatch, [GIFT])
    screen = await open_promos(admin)
    assert "Активировали" not in screen.text
    assert "🎫 GIFT (Скидка 10%) (7/20)" in labels(screen)
    await admin.feed(press(admin.button("GIFT"), OWNER))
    body = last(admin).text
    assert "Активировали: 5 чел. · Использовано: 7" in body
    assert "Общий лимит: 20 · Осталось: 13" in body and "На аккаунт: 1" in body
    assert any("Удалить промокод" in label for label in labels(last(admin)))


async def test_reserves_of_unpaid_orders_are_apart_from_completed_uses(admin, monkeypatch):
    """`test_fixed_discount_reservation_is_separate_from_completed_use`."""
    listed(
        admin,
        monkeypatch,
        [
            dict(
                code="111TEST",
                enabled=True,
                reward_type="fixed_rub",
                amount_rub="2222",
                total_limit=1,
                redeemed_count=0,
                activated_users=1,
                remaining_uses=0,
                reserved_count=1,
            )
        ],
    )
    screen = await open_promos(admin)
    assert "🎫 111TEST (Скидка 2 222,00 ₽) (0/1)" in labels(screen)
    assert "резерв" not in screen.text.lower()
    await admin.feed(press(admin.button("111TEST"), OWNER))
    body = last(admin).text
    assert "Использовано: 0" in body and "Осталось: 0" in body
    assert (
        "Резервы неоплаченных заказов: 1. Они учитываются в остатке, но не в использованных."
        in body
    )
    assert "delete_bot_promo" not in admin.admin_calls


async def test_pages_keep_older_codes_reachable_and_unlimited_codes_say_so(admin, monkeypatch):
    """`test_unlimited_promo_and_pagination_do_not_hide_older_codes` (five codes a page)."""
    listed(
        admin,
        monkeypatch,
        [
            dict(
                code=f"P{i}",
                reward_type="percent",
                percent="10",
                total_limit=None,
                remaining_uses=None,
                per_account_limit=2,
                activated_users=0,
                redeemed_count=0,
            )
            for i in range(7)
        ],
    )
    screen = await open_promos(admin)
    shown = labels(screen)
    assert any("P4 " in label for label in shown) and not any("P5 " in label for label in shown)
    await admin.feed(press(admin.button("Следующая"), OWNER))
    shown = labels(last(admin))
    assert (
        "🎫 P6 (Скидка 10%) (0/без лимита)" in shown
        and "🎫 P5 (Скидка 10%) (0/без лимита)" in shown
    )
    assert not any("P4 " in label for label in shown)
    await admin.feed(press(admin.button("P6"), OWNER))
    body = last(admin).text
    assert "Общий лимит: без лимита · Осталось: без лимита" in body and "На аккаунт: 2" in body


async def test_a_delete_warns_that_history_stays_and_a_repeated_confirmation_deletes_once(admin):
    """`test_promo_delete_requires_current_confirmation_and_retains_history_notice`."""
    save = await to_review(admin, "GIFT")
    await admin.feed(press(save, OWNER))
    await admin.feed(press(admin.button("Промокоды"), OWNER))
    await admin.feed(press(admin.button("GIFT"), OWNER))
    await admin.feed(press(admin.button("Удалить промокод"), OWNER))
    body = last(admin).text
    assert "Удалить промокод GIFT?" in body
    assert "История использования и финансовые операции сохранятся." in body
    assert "GIFT" in promos(admin) and "delete_bot_promo" not in admin.admin_calls
    confirm = admin.button("Удалить промокод")
    await admin.feed(press(confirm, OWNER))
    assert "Промокод удалён. История использования сохранена." in last(admin).text
    assert "GIFT" not in promos(admin)
    await admin.feed(press(confirm, OWNER))
    assert "Промокод удалён" in last(admin).text
    with admin.runtime.db.transaction() as session:
        deletes = session.scalars(
            select(Audit.reason).where(Audit.action == "bot_promo_delete", Audit.target == "GIFT")
        ).all()
    assert deletes == ["Удаление промокода GIFT через Telegram"]


async def test_leaving_the_delete_confirmation_deletes_nothing(admin):
    """Part of `test_delete_cancel_returns_to_detail_and_original_list_page`: «Назад» and a
    stray text on the confirmation delete nothing; «Назад» leads back to the card."""
    save = await to_review(admin, "KEEP")
    await admin.feed(press(save, OWNER))
    await admin.feed(press(admin.button("Промокоды"), OWNER))
    await admin.feed(press(admin.button("KEEP"), OWNER))
    await admin.feed(press(admin.button("Удалить промокод"), OWNER))
    assert "Удалить промокод KEEP?" in last(admin).text
    await admin.feed(message("не удалять", OWNER))
    await admin.feed(press(admin.button("Назад"), OWNER))
    assert "KEEP · " in last(admin).text and "Удалить промокод KEEP?" not in last(admin).text
    assert "KEEP" in promos(admin) and "delete_bot_promo" not in admin.admin_calls


async def test_back_returns_to_the_card_and_to_the_list_page_it_was_opened_from(admin, monkeypatch):
    """`test_delete_cancel_returns_to_detail_and_original_list_page` (plan 10.16, Б5): from
    the delete confirmation «Назад» opens the card, from the card the page of the list the card
    was opened from, not the first one."""
    listed(
        admin,
        monkeypatch,
        [
            dict(
                code=f"P{i}",
                reward_type="percent",
                percent="10",
                total_limit=None,
                remaining_uses=None,
                per_account_limit=1,
                activated_users=0,
                redeemed_count=0,
            )
            for i in range(7)
        ],
    )
    await open_promos(admin)
    await admin.feed(press(admin.button("Следующая"), OWNER))
    await admin.feed(press(admin.button("P6"), OWNER))
    await admin.feed(press(admin.button("Удалить промокод"), OWNER))
    assert "Удалить промокод P6?" in last(admin).text
    await admin.feed(press(admin.button("Назад"), OWNER))
    assert "P6 · Скидка 10%" in last(admin).text
    await admin.feed(press(admin.button("Назад"), OWNER))
    shown = labels(last(admin))
    assert any("P6 " in label for label in shown) and not any("P4 " in label for label in shown)
    assert "delete_bot_promo" not in admin.admin_calls
