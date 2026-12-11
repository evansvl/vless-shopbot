"""Promo codes in the Telegram admin (row 3.7, commit 10) [M].

A real runtime on Postgres. The owner creates, lists and deletes promo codes as in the old bot;
every `Admin` call is preceded by `authorize_admin(actor, "promos_write")`; a saved draft
saved again stays one promo; an existing code is never replaced. Hypothesis: the parsed reward
is never negative, zero, NaN or over its limit.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from sqlalchemy import select

from shop_bot.standalone.telegram_admin.promos import (
    MAX_AMOUNT,
    parse_code,
    parse_limit,
    parse_reward,
    percent,
    rub,
)
from shop_bot.standalone.telegram_admin.render import money
from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.db import Account, Product

from .drafts import refused_after_losing, stale_for_second_admin
from .test_identity import OWNER, SECOND, Admin, message, press

pytestmark = pytest.mark.money


@pytest.fixture
async def admin(running_installation, monkeypatch):
    world = Admin(running_installation, monkeypatch)
    world.admin_calls = []
    backend = running_installation.admin
    for name in ("bot_promos", "save_bot_promo", "create_bot_promo", "delete_bot_promo"):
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
                internal_squad_uuid="00000000-0000-4000-8000-00000000c003",
            )
        )
    try:
        yield world
    finally:
        await world.close()


def last(admin):
    return admin.screens()[-1]


def promos(admin):
    return {p["code"]: p for p in admin.runtime.admin.bot_promos(owner_account(admin))}


def owner_account(admin):
    from sqlalchemy import select

    from vless_shopbot_infrastructure.db import Account

    with admin.runtime.db.transaction() as session:
        return session.scalar(select(Account.id).where(Account.telegram_id == OWNER))


async def open_promos(admin):
    await admin.feed(message("/start", OWNER))
    await admin.feed(press(admin.button("Админ-панель"), OWNER))
    await admin.feed(press(admin.button("Промокоды"), OWNER))


async def create(admin, code, kind, value, audience="Все клиенты", limit=None):
    await open_promos(admin)
    await admin.feed(press(admin.button("Создать промокод"), OWNER))
    await admin.feed(message(code, OWNER))
    await admin.feed(press(admin.button(kind), OWNER))
    await admin.feed(message(value, OWNER))
    if kind == "Бесплатные дни":
        await admin.feed(press(admin.button("Промо-тариф"), OWNER))
    await admin.feed(press(admin.button(audience), OWNER))
    if limit is None:
        await admin.feed(press(admin.button("Без лимита"), OWNER))
    else:
        await admin.feed(message(str(limit), OWNER))


async def test_a_percent_promo_is_created_once_even_when_saved_twice(admin):
    await create(admin, "spring", "Скидка в процентах", "15,5", limit=100)
    screen = last(admin)
    assert "Код: SPRING" in screen.text and "Награда: Скидка 15,5%" in screen.text
    assert "Всего активаций: 100" in screen.text
    assert "SPRING" not in promos(admin)  # nothing before «Сохранить»
    token = admin.button("Сохранить промокод")
    await admin.feed(press(token, OWNER))
    assert "Промокод сохранён" in last(admin).text
    await admin.feed(press(token, OWNER))
    assert "Промокод сохранён" in last(admin).text
    saved = promos(admin)
    assert list(saved) == ["SPRING"]
    assert (saved["SPRING"]["percent"], saved["SPRING"]["total_limit"]) == ("15.5", 100)
    assert admin.admin_calls.count("create_bot_promo") == 2


async def test_free_days_and_fixed_rubles(admin):
    await create(admin, "DAYS", "Бесплатные дни", "30", audience="Только новые")
    assert "Бесплатный доступ: 30 дней" in last(admin).text
    await admin.feed(press(admin.button("Сохранить промокод"), OWNER))
    await create(admin, "RUB", "Скидка в рублях", "99,9", audience="При продлении", limit=5)
    assert "Скидка 99,90 ₽" in last(admin).text
    await admin.feed(press(admin.button("Сохранить промокод"), OWNER))
    saved = promos(admin)
    assert saved["DAYS"]["reward_days"] == 30 and saved["DAYS"]["product_id"] == "example-promo"
    assert saved["DAYS"]["audience"] == "first_purchase"
    assert (saved["RUB"]["amount_rub"], saved["RUB"]["audience"]) == ("99.90", "renewal")


async def test_wrong_values_keep_the_input(admin):
    await open_promos(admin)
    await admin.feed(press(admin.button("Создать промокод"), OWNER))
    await admin.feed(message("не код", OWNER))
    assert "Код: 1-40" in last(admin).text
    await admin.feed(message("OK1", OWNER))
    await admin.feed(press(admin.button("Скидка в процентах"), OWNER))
    for wrong in ("0", "-5", "101", "NaN", "abc"):
        await admin.feed(message(wrong, OWNER))
        assert "Проверьте значение" in last(admin).text, wrong
    await admin.feed(message("100", OWNER))
    assert "Кто может использовать код" in last(admin).text


async def test_an_existing_code_is_never_replaced(admin):
    await create(admin, "SAME", "Скидка в процентах", "10")
    await admin.feed(press(admin.button("Сохранить промокод"), OWNER))
    await open_promos(admin)
    await admin.feed(press(admin.button("Создать промокод"), OWNER))
    await admin.feed(message("same", OWNER))
    assert "Такой код уже есть" in last(admin).text
    # A draft reviewed before another admin saved the same code with other terms.
    await create(admin, "LATE", "Скидка в процентах", "50")
    token = admin.button("Сохранить промокод")
    admin.runtime.admin.save_bot_promo(
        owner_account(admin), {"code": "LATE", "percent": "5", "audience": "all"}, "Пример причины"
    )
    await admin.feed(press(token, OWNER))
    assert "уже есть" in last(admin).text
    assert promos(admin)["LATE"]["percent"] == "5"


async def test_a_promo_is_deleted_after_a_confirmation(admin):
    await create(admin, "GONE", "Скидка в процентах", "10")
    await admin.feed(press(admin.button("Сохранить промокод"), OWNER))
    await admin.feed(press(admin.button("Промокоды"), OWNER))
    await admin.feed(press(admin.button("GONE"), OWNER))
    assert "GONE · Скидка 10%" in last(admin).text
    await admin.feed(press(admin.button("Удалить промокод"), OWNER))
    assert "Удалить промокод GONE?" in last(admin).text
    assert "GONE" in promos(admin)
    await admin.feed(press(admin.button("Удалить промокод"), OWNER))
    assert "Промокод удалён" in last(admin).text
    assert "GONE" not in promos(admin)


async def test_every_admin_call_is_authorized_on_the_server_first(admin, monkeypatch):
    await open_promos(admin)
    token = admin.button("Создать промокод")
    real = admin.console.real.authorize_admin

    def refuse(actor, capability="users_read"):
        if capability == "promos_write":
            raise DomainError(
                "staff_permission_denied", "Это действие доступно только владельцу.", 403
            )
        return real(actor, capability)

    monkeypatch.setattr(admin.console.real, "authorize_admin", refuse)
    admin.admin_calls.clear()
    await admin.feed(press(token, OWNER))
    await admin.feed(message("X1", OWNER))
    assert admin.admin_calls == []
    assert "только владельцу" in last(admin).text


async def test_without_promos_write_there_is_no_section(admin, monkeypatch):
    await open_promos(admin)
    token = admin.button("Создать промокод")
    real = admin.console.real.capabilities

    def without(actor):
        info = real(actor)
        return {**info, "capabilities": sorted(set(info["capabilities"]) - {"promos_write"})}

    monkeypatch.setattr(admin.console.real, "capabilities", without)
    admin.admin_calls.clear()
    await admin.feed(press(token, OWNER))
    assert "Действие недоступно" in last(admin).text
    await admin.feed(press(admin.button("Главное меню"), OWNER))
    await admin.feed(press(admin.button("Админ-панель"), OWNER))
    labels = [b.text for row in last(admin).reply_markup.inline_keyboard for b in row]
    assert not any("Промокоды" in label for label in labels)
    assert admin.admin_calls == []


KIND = st.sampled_from(["percent", "fixed_rub", "free_days"])
NUMBERS = st.one_of(
    st.decimals(allow_nan=True, allow_infinity=True).map(str),
    st.integers(-(10**12), 10**12).map(str),
    st.text(alphabet="0123456789,.-+eEnaNIif ", max_size=14),
)


@given(KIND, NUMBERS)
def test_a_parsed_reward_is_never_negative_nan_or_over_its_limit(kind, text):
    try:
        reward = parse_reward(kind, text)
    except ValueError:
        return
    if kind == "percent":
        value = Decimal(reward["percent"])
        assert value.is_finite() and 0 < value <= 100
    elif kind == "fixed_rub":
        value = Decimal(reward["amount_rub"])
        assert value.is_finite() and 0 < value <= MAX_AMOUNT and value.as_tuple().exponent == -2
    else:
        assert type(reward["reward_days"]) is int and 1 <= reward["reward_days"] <= 3650


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        ("percent", "0"),
        ("percent", "100.01"),
        ("percent", "-1"),
        ("percent", "NaN"),
        ("percent", "Infinity"),
        ("fixed_rub", "0.001"),
        ("fixed_rub", "100000000"),
        ("fixed_rub", "-0.01"),
        ("free_days", "1.5"),
        ("free_days", "3651"),
        ("free_days", "0"),
    ],
)
def test_rewards_out_of_range_fail(kind, text):
    with pytest.raises(ValueError):
        parse_reward(kind, text)


@given(st.text(max_size=12))
def test_a_limit_is_a_positive_ascii_integer(text):
    try:
        limit = parse_limit(text)
    except ValueError:
        return
    assert type(limit) is int and 1 <= limit <= 2_147_483_647


@given(st.text(max_size=45))
def test_a_code_is_uppercase_latin_digits_dash_underscore(text):
    try:
        code = parse_code(text)
    except ValueError:
        return
    assert 1 <= len(code) <= 40 and all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for c in code)


@pytest.mark.parametrize("text", ["0", "-1", "+5", "1.0", "١٢", "²", "2147483648", ""])
def test_limits_out_of_range_or_not_ascii_digits_fail(text):
    with pytest.raises(ValueError):
        parse_limit(text)


async def test_losing_promos_write_before_save_refuses_it(admin, monkeypatch):
    await create(admin, "spring", "Скидка в процентах", "10")
    token = admin.button("Сохранить промокод")
    calls = len(admin.admin_calls)
    await refused_after_losing(admin, monkeypatch, "promos_write", token)
    assert admin.admin_calls[calls:] == []


async def test_a_second_admin_gets_the_stale_screen_for_the_owner_s_promo(admin):
    await create(admin, "spring", "Скидка в процентах", "10")
    calls = len(admin.admin_calls)
    await stale_for_second_admin(admin, admin.button("Сохранить промокод"))
    assert admin.admin_calls[calls:] == []


async def test_a_stale_save_never_touches_terms_set_in_the_web_panel(admin):
    """The bot only creates: a web promo with the draft's code and dates stays as it is."""
    await create(admin, "WEB", "Скидка в процентах", "10")
    token = admin.button("Сохранить промокод")
    web = {
        "code": "WEB",
        "percent": "10",
        "audience": "all",
        "ends_at": "2027-01-31T00:00:00+00:00",
    }
    admin.runtime.admin.save_bot_promo(owner_account(admin), web, "Пример причины")
    before = promos(admin)["WEB"]
    await admin.feed(press(token, OWNER))
    assert "уже есть" in last(admin).text
    assert promos(admin)["WEB"] == before and before["ends_at"] == web["ends_at"]


async def test_two_creates_of_one_code_overlapping_in_postgres_make_one_promo(admin, monkeypatch):
    """Two admins create X with other terms at once: one promo, the other refused «уже есть».

    «a» holds inside its transaction after writing (at the audit), «b» waits on the promo
    write lock in Postgres (`Overlap`)."""
    from vless_shopbot_infrastructure.admin import Admin as Backend

    from ..races import Overlap, race_sync

    await admin.feed(message("/start", OWNER))
    await admin.feed(message("/start", SECOND))
    backend = admin.runtime.admin
    with admin.runtime.db.transaction() as session:
        ids = {
            uid: session.scalar(select(Account.id).where(Account.telegram_id == uid))
            for uid in (OWNER, SECOND)
        }
    with Overlap(admin.runtime.db.engine, {"a": ("b",)}) as overlap:
        monkeypatch.setattr(Backend, "audit", overlap.after(Backend.audit))

        def racer(name, uid, percent):
            async def call():
                return backend.create_bot_promo(
                    ids[uid], {"code": "X", "percent": percent}, "Пример причины", "k-" + name
                )

            return overlap.racer(name, call, after="a" if name == "b" else None)

        outcomes = race_sync(
            *(
                lambda r=racer(*args): asyncio.run(r())
                for args in (("a", OWNER, "10"), ("b", SECOND, "20"))
            )
        )
    first, second = outcomes
    assert first.ok and first.value["percent"] == "10"
    assert isinstance(second.error, DomainError) and "уже есть" in second.error.message
    assert promos(admin)["X"]["percent"] == "10"


@pytest.mark.parametrize(
    "text",
    ["1e-999999999", "1E2", "1e+2", "10e0", "0x10", "1_0", "١٠", "1.5.5", "12.345", "1" * 9, " "],
)
@pytest.mark.parametrize("kind", ["percent", "fixed_rub", "free_days"])
def test_exponents_and_long_or_odd_numbers_are_refused(kind, text):
    with pytest.raises(ValueError):
        parse_reward(kind, text)


@settings(max_examples=500, deadline=200)
@given(KIND, st.text(max_size=4096))
def test_any_text_is_parsed_quickly_into_a_short_value(kind, text):
    try:
        reward = parse_reward(kind, text)
    except ValueError:
        return
    assert all(len(str(value)) <= 12 for value in reward.values())


@settings(max_examples=500, deadline=200)
@given(
    st.one_of(
        st.decimals(allow_nan=True, allow_infinity=True).map(str),
        st.from_regex(r"-?[0-9]{1,3}[eE][+-]?[0-9]{1,10}", fullmatch=True),
    )
)
@example("8.00000003760641623504810916E-12")  # 41 characters before the two decimals
def test_shown_amounts_stay_short_whatever_the_server_stores(value):
    assert len(percent(value)) <= 40 and len(rub(value)) <= 40 and len(money(value)) <= 40


@pytest.mark.parametrize(
    ("value", "shown"), [("15.5", "15,5%"), ("10", "10%"), ("100", "100%"), ("12.345", "12,35%")]
)
def test_a_percent_is_shown_with_at_most_two_decimals(value, shown):
    assert percent(value) == shown
