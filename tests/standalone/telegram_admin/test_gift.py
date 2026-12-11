"""«Подарить доступ» in the Telegram admin (row 3.7, commit 9) [M].

A real runtime on Postgres. A reviewed gift saved twice, or by two presses at the same moment,
grants once: the key of the draft is in the «Сохранить» button and the server is idempotent by
it. Days are 1 to 3660 ASCII digits, as in the old bot.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import func, select

from shop_bot.standalone.telegram_admin.gift import parse_days
from vless_shopbot_infrastructure.admin_operations import AdminOperations
from vless_shopbot_infrastructure.db import Account, Product, Segment, Subscription

from ..races import Overlap, race_sync
from .drafts import refused_after_losing, stale_for_second_admin
from .test_identity import OWNER, STRANGER, Admin, message, press

pytestmark = pytest.mark.money

PRODUCT = "example-gift"


@pytest.fixture
async def admin(running_installation, monkeypatch):
    world = Admin(running_installation, monkeypatch)
    with world.runtime.db.transaction() as session:
        session.add(
            Product(
                id=PRODUCT,
                code=PRODUCT,
                name="Подарочный",
                tier_level=0,
                price=150,
                currency="RUB",
                included_devices=1,
                internal_squad_uuid="00000000-0000-4000-8000-00000000c002",
            )
        )
    try:
        yield world
    finally:
        await world.close()


def last(admin):
    return admin.screens()[-1]


def labels(admin):
    return [b.text for row in last(admin).reply_markup.inline_keyboard for b in row]


async def to_review(admin, days="30"):
    """The gift of PRODUCT to the customer STRANGER up to its review; the customer's id."""
    await admin.feed(message("/start", STRANGER))
    with admin.runtime.db.transaction() as session:
        target = session.scalar(select(Account.id).where(Account.telegram_id == STRANGER))
    await admin.feed(message("/start", OWNER))
    await admin.feed(press(admin.button("Админ-панель"), OWNER))
    await admin.feed(press(admin.button("Пользователи"), OWNER))
    await admin.feed(message(str(STRANGER), OWNER))
    await admin.feed(press(admin.button(str(STRANGER)), OWNER))
    await admin.feed(press(admin.button("Подарить доступ"), OWNER))
    await admin.feed(press(admin.button("Подарочный"), OWNER))
    assert "Сколько дней" in last(admin).text
    await admin.feed(message(days, OWNER))
    return target


def grants(admin, target):
    with admin.runtime.db.transaction() as session:
        subscriptions = session.scalars(
            select(Subscription).where(Subscription.account_id == target)
        ).all()
        segments = session.scalar(
            select(func.count())
            .select_from(Segment)
            .where(Segment.subscription_id.in_([s.id for s in subscriptions]))
        )
        return len(subscriptions), segments, [s.expires_at for s in subscriptions]


async def test_a_gift_is_reviewed_and_granted_once_on_a_second_press(admin):
    target = await to_review(admin)
    screen = last(admin)
    assert "Дней в подарок: 30" in screen.text and "Тариф: Подарочный" in screen.text
    assert grants(admin, target)[:2] == (0, 0)  # nothing before «Сохранить»
    token = admin.button("Сохранить")
    await admin.feed(press(token, OWNER))
    assert "Подарок сохранён" in last(admin).text
    count, segments, (expires,) = grants(admin, target)
    assert (count, segments) == (1, 1)
    await admin.feed(press(token, OWNER))
    assert "Подарок сохранён" in last(admin).text  # the first result, not an error
    assert grants(admin, target) == (1, 1, [expires])
    with admin.runtime.db.transaction() as session:
        start = session.scalar(
            select(Segment.starts_at).where(Segment.subscription_id.is_not(None))
        )
    assert expires - start == timedelta(days=30)


async def test_two_presses_at_once_grant_once(admin):
    target = await to_review(admin, "7")
    token = admin.button("Сохранить")
    await asyncio.gather(admin.feed(press(token, OWNER)), admin.feed(press(token, OWNER)))
    assert admin.console.calls.count("bot_grant") == 2  # both presses reached the server
    assert grants(admin, target)[:2] == (1, 1)


async def test_wrong_days_keep_the_input_until_they_are_right(admin):
    await to_review(admin, "0")
    assert "Введите число дней" in last(admin).text
    assert not any("Сохранить" in label for label in labels(admin))
    await admin.feed(message("3661", OWNER))
    assert "Введите число дней" in last(admin).text
    await admin.feed(message("15", OWNER))
    assert "Дней в подарок: 15" in last(admin).text


async def test_without_subscriptions_manage_there_is_no_gift(admin, monkeypatch):
    real = admin.console.real.capabilities

    def without(actor):
        info = real(actor)
        return {
            **info,
            "capabilities": sorted(set(info["capabilities"]) - {"subscriptions_manage"}),
        }

    await admin.feed(message("/start", STRANGER))
    await admin.feed(message("/start", OWNER))
    await admin.feed(press(admin.button("Админ-панель"), OWNER))
    await admin.feed(press(admin.button("Пользователи"), OWNER))
    await admin.feed(message(str(STRANGER), OWNER))
    await admin.feed(press(admin.button(str(STRANGER)), OWNER))
    token = admin.button("Подарить доступ")
    monkeypatch.setattr(admin.console.real, "capabilities", without)
    await admin.feed(press(token, OWNER))
    assert "Действие недоступно" in last(admin).text
    await admin.feed(press(admin.button("Главное меню"), OWNER))
    await admin.feed(press(admin.button("Админ-панель"), OWNER))
    await admin.feed(press(admin.button("Пользователи"), OWNER))
    await admin.feed(message(str(STRANGER), OWNER))
    await admin.feed(press(admin.button(str(STRANGER)), OWNER))
    assert not any("Подарить" in label for label in labels(admin))
    assert "bot_grant" not in admin.console.calls


@given(st.text(max_size=6))
def test_days_are_ascii_digits_from_1_to_3660(text):
    expected = text.isascii() and text.isdigit() and 1 <= int(text) <= 3660
    try:
        assert parse_days(text) == int(text) and expected
    except ValueError:
        assert not expected


@pytest.mark.parametrize("text", ["1", "3660", "0007"])
def test_days_edges_pass(text):
    assert parse_days(text) == int(text)


@pytest.mark.parametrize("text", ["0", "3661", "-1", "+5", "1.5", "٣", "²", " 5", ""])
def test_days_out_of_range_or_not_ascii_digits_fail(text):
    with pytest.raises(ValueError):
        parse_days(text)


async def test_losing_subscriptions_manage_before_save_refuses_it(admin, monkeypatch):
    await to_review(admin)
    token = admin.button("Сохранить")
    await refused_after_losing(admin, monkeypatch, "subscriptions_manage", token, "bot_grant")


async def test_a_second_admin_gets_the_stale_screen_for_the_owner_s_save(admin):
    await to_review(admin)
    await stale_for_second_admin(admin, admin.button("Сохранить"), "bot_grant")


async def test_two_grants_with_one_key_overlapping_in_postgres_grant_once(admin, monkeypatch):
    """Two presses of one admin are serialized by its update lock (`RedisEventIsolation`), so
    the server's idempotency is raced directly: «a» holds inside its transaction after the
    permission check, «b» waits on the actor's row lock in Postgres (`Overlap`), then finds
    the marker of «a»."""
    target = await to_review(admin, "7")
    with admin.runtime.db.transaction() as session:
        actor = session.scalar(select(Account.id).where(Account.telegram_id == OWNER))
    bot_admin = admin.console.real
    with Overlap(admin.runtime.db.engine, {"a": ("b",)}) as overlap:
        monkeypatch.setattr(AdminOperations, "_guard", overlap.after(AdminOperations._guard))

        def grant():
            return bot_admin.bot_grant(
                actor, target, PRODUCT, 7, "bot-gift:race", "Пример причины", confirmed=True
            )

        def racer(name):
            async def call():
                return grant()

            return overlap.racer(name, call, after="a" if name == "b" else None)

        outcomes = race_sync(*(lambda r=racer(n): asyncio.run(r()) for n in "ab"))
    first, second = (outcome.unwrap() for outcome in outcomes)
    assert first == second and grants(admin, target)[:2] == (1, 1)


@pytest.mark.parametrize("text", ["1e3", "1E3", "00030", "0" * 4095 + "1", "1_000"])
def test_days_with_an_exponent_or_too_many_digits_fail(text):
    with pytest.raises(ValueError):
        parse_days(text)
