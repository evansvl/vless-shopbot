"""Row 3.6 on the core app: promo codes, free days, help topics, profile and bonuses.

The `*_flow` functions take any `ScreenBackend`; tests/standalone/screens runs the same flows on
Postgres. The rest checks what only the memory backend can switch: capabilities, ownership and
consent.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from vless_shopbot_core.bot import info
from vless_shopbot_core.models import (
    ProfileStats,
    Promo,
    TariffGroup,
    TariffOption,
    TgUser,
)
from vless_shopbot_core.testing.fakes import MemoryHarness, MemoryPlatform
from vless_shopbot_core.texts import TEXTS, render

from .fixture import LIMITED_SID, NOW, PROMO_CODE, TARIFFS, Fixture, MemoryScreens
from .runner import World, callback_update, message_update, open_world

DAYS_CODE = "DAYS7"
DAYS_MORE = "DAYS3"
ERROR_TITLE = TEXTS["error_title"].default


# Helpers


async def send(world: World, text: str) -> None:
    await world.app.feed(world.bot, message_update(world, text))


async def press(world: World, label: str, *, last_screen: bool = True) -> dict:
    """Presses the button and returns the update, so a test can feed it again."""
    data, message_id = world.session.find(label, last_screen=last_screen)
    update = callback_update(world, data, message_id)
    await world.app.feed(world.bot, update)
    return update


def screen(world: World) -> tuple[str, list[str]]:
    """Text and button labels of the last message sent or edited."""
    for call in reversed(world.session.calls):
        text = getattr(call, "text", None)
        if text is not None:
            markup = getattr(call, "reply_markup", None)
            rows = markup.inline_keyboard if markup is not None else []
            return text, [button.text for row in rows for button in row]
    raise AssertionError("nothing was shown")


async def add_days_code(world: World, code: str = DAYS_CODE, days: int = 7) -> None:
    promo = Promo(code=code, reward_type="free_days", reward_days=days, tariff_id="standard")
    await world.harness.add_promo(world.scope, promo)


def ports(world: World):
    return world.harness.backends(world.scope)


async def expiry(world: World, sid: str):
    sub = await ports(world).subscriptions.get(world.scope, world.seeded.customer_id, sid)
    assert sub is not None
    return sub.expires_at


# Flows for every backend


async def free_days_create_then_extend_a_subscription_flow(backend) -> None:
    world = await open_world(backend, Fixture(subscriptions=False))
    try:
        await add_days_code(world)
        await add_days_code(world, DAYS_MORE, 3)
        customer = world.seeded.customer_id
        await send(world, "/promo")
        assert render("promo_guide") in screen(world)[0]
        await send(world, DAYS_CODE)
        text = screen(world)[0]
        assert "Бесплатный доступ: 7 дней" in text and render("promo_new_subscription") in text
        await press(world, "Подтвердить")
        text, labels = screen(world)
        assert render("promo_claimed") in text and "🎫 Открыть подписку" in labels
        subs = await ports(world).subscriptions.list(world.scope, customer)
        assert [sub.tariff_id for sub in subs] == ["standard"]
        sid = subs[0].id
        await press(world, "Открыть подписку")
        assert ERROR_TITLE not in screen(world)[0] and "Стандартный" in screen(world)[0]
        # A second code extends the only subscription after the confirmation.
        before = await expiry(world, sid)
        await send(world, "/promo")
        await send(world, DAYS_MORE)
        text = screen(world)[0]
        assert "Бесплатный доступ: 3 дня" in text and "Подписка: Стандартный" in text
        confirm = await press(world, "Подтвердить")
        assert render("promo_claimed") in screen(world)[0]
        assert await expiry(world, sid) == before + timedelta(days=3)
        # Telegram repeats the update: the same request key, the days are added once.
        await world.app.feed(world.bot, confirm)
        assert render("promo_claimed") in screen(world)[0]
        assert await expiry(world, sid) == before + timedelta(days=3)
        # A second tap is a new update: the port refuses the used code, as today.
        await press(world, "Подтвердить", last_screen=False)
        assert ERROR_TITLE in screen(world)[0]
        assert await expiry(world, sid) == before + timedelta(days=3)
        assert len(await ports(world).subscriptions.list(world.scope, customer)) == 1
    finally:
        await world.close()


async def bad_codes_keep_the_bot_waiting_flow(backend) -> None:
    world = await open_world(backend, Fixture())
    try:
        await send(world, "/promo")
        await send(world, "two words")
        assert render("promo_invalid") in screen(world)[0]
        await send(world, "NO-SUCH-CODE")
        assert ERROR_TITLE in screen(world)[0]
        await send(world, PROMO_CODE)
        text, labels = screen(world)
        assert render("promo_pending") in text and "Скидка 10%" in text
        assert "▶️ Открыть каталог" in labels
        # «Промокод» with a waiting code shows it and takes a new one (spec 4.5 step 4).
        await send(world, "/promo")
        text = screen(world)[0]
        assert render("promo_pending") in text and render("promo_replace_hint") in text
        await world.harness.add_promo(
            world.scope, Promo(code="FIXED300", reward_type="fixed", amount_kop=30_000)
        )
        await send(world, "FIXED300")
        text = screen(world)[0]
        assert text.startswith(
            f"<b>🎟 Промокод</b>\n\n{render('promo_replaced', {'code': PROMO_CODE})}\n\n"
        )
        assert "Скидка 300,00 ₽" in text
        active = await ports(world).promos.active(world.scope, world.seeded.customer_id)
        assert active is not None and active.code == "FIXED300"
        # The same code again is no replacement.
        await send(world, "/promo")
        await send(world, "FIXED300")
        assert "заменён" not in screen(world)[0]
    finally:
        await world.close()


# Memory


async def test_free_days_create_then_extend_a_subscription():
    await free_days_create_then_extend_a_subscription_flow(MemoryScreens())


async def test_free_days_ask_which_subscription_to_extend():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await add_days_code(world)
        before = await expiry(world, LIMITED_SID)
        await send(world, "/promo")
        await send(world, DAYS_CODE)
        text, labels = screen(world)
        assert render("promo_choose_subscription") in text
        assert labels[:2] == ["🎫 Стандартный", "🎫 Универсальный"]
        await press(world, "Стандартный")
        assert "Подписка: Стандартный" in screen(world)[0]
        await press(world, "Подтвердить")
        assert render("promo_claimed") in screen(world)[0]
        assert await expiry(world, LIMITED_SID) == before + timedelta(days=7)
    finally:
        await world.close()


async def test_bad_codes_keep_the_bot_waiting():
    await bad_codes_keep_the_bot_waiting_flow(MemoryScreens())


def memory_backend(**kwargs) -> MemoryScreens:
    backend = MemoryScreens()
    backend.platform = MemoryPlatform(now=NOW, tariffs=kwargs.pop("tariffs", TARIFFS), **kwargs)
    backend.harness = MemoryHarness(backend.platform)
    return backend


async def test_free_days_for_a_subscription_moved_away_are_refused():
    backend = MemoryScreens()
    world = await open_world(backend, Fixture())
    try:
        await add_days_code(world)
        await send(world, "/promo")
        await send(world, DAYS_CODE)
        await press(world, "Стандартный")
        before = await expiry(world, LIMITED_SID)
        other = await ports(world).customers.touch(world.scope, TgUser(id=202), None)
        await world.harness.reassign_subscription(world.scope, LIMITED_SID, other.id)
        await press(world, "Подтвердить")
        assert render("not_found_title") in screen(world)[0]
        sub = await ports(world).subscriptions.get(world.scope, other.id, LIMITED_SID)
        assert sub is not None and sub.expires_at == before
    finally:
        await world.close()


async def test_free_days_need_consent_to_the_current_documents():
    backend = MemoryScreens()
    world = await open_world(backend, Fixture())
    try:
        await add_days_code(world)
        await send(world, "/promo")
        await send(world, DAYS_CODE)
        await press(world, "Стандартный")
        state = backend.platform.state(world.scope)
        terms = replace(state.legal.terms, conditions_hash="changed", version=2)
        state.legal = replace(state.legal, terms=terms)
        before = await expiry(world, LIMITED_SID)
        await press(world, "Подтвердить")
        text, labels = screen(world)
        assert render("legal_body", {"brand": "Example VPN"}) in text
        assert "✅ Принимаю условия" in labels
        assert await expiry(world, LIMITED_SID) == before
        # After consent the old «Подтвердить» applies the code.
        await press(world, "Принимаю условия")
        await press(world, "Подтвердить", last_screen=False)
        assert render("promo_claimed") in screen(world)[0]
        assert await expiry(world, LIMITED_SID) == before + timedelta(days=7)
    finally:
        await world.close()


async def test_sections_follow_the_capabilities():
    world = await open_world(memory_backend(capabilities=frozenset()), Fixture())
    try:
        await send(world, "/start")
        labels = screen(world)[1]
        assert not any("Промокод" in label or "Бонусы" in label for label in labels)
        await send(world, "/promo")
        assert render("not_found_title") in screen(world)[0]
        await send(world, "/help")
        labels = screen(world)[1]
        assert "🏷 Промокоды и скидки" not in labels
        assert "👥 Реферальная программа" not in labels
        assert "💬 О проекте" in labels  # the shop has an «О проекте» text
        await send(world, "/start")
        await press(world, "Профиль")
        text, labels = screen(world)
        assert render("profile_bonus") not in text and render("profile_spent") in text
        assert not any("Реферальная" in label for label in labels)
    finally:
        await world.close()


async def test_referral_topic_and_buttons_follow_the_setting():
    backend = MemoryScreens()
    world = await open_world(backend, Fixture())
    try:
        await world.harness.store_raw_setting(world.scope, "referrals.enabled", False)
        await send(world, "/help")
        assert "👥 Реферальная программа" not in screen(world)[1]
        await send(world, "/start")
        await press(world, "Бонусы")
        assert not any("Реферальная" in label for label in screen(world)[1])
    finally:
        await world.close()


async def test_about_shows_the_channel_and_the_documents():
    backend = MemoryScreens()
    world = await open_world(backend, Fixture())
    try:
        await world.harness.store_raw_setting(world.scope, "channel.url", "https://t.me/example")
        await send(world, "/help")
        await press(world, "О проекте")
        text, labels = screen(world)
        assert text.startswith("<b>🛟 О проекте</b>\n\nExample VPN")
        assert labels[:4] == [
            "📢 Перейти в канал",
            "📄 Пользовательское соглашение",
            "🔒 Политика конфиденциальности",
            "↩️ Возвраты",
        ]
    finally:
        await world.close()


async def test_bonuses_show_the_waiting_code():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await send(world, "/promo")
        await send(world, PROMO_CODE)
        await send(world, "/start")
        await press(world, "Бонусы")
        text = screen(world)[0]
        assert text.startswith("<b>🎉 Бонусы</b>\n\nБонусный баланс: 0,00 ₽\n")
        assert f"Промокод {PROMO_CODE}: Скидка 10%" in text
    finally:
        await world.close()


async def test_a_topic_the_bot_no_longer_has_is_not_found():
    world = await open_world(MemoryScreens(), Fixture())
    try:
        await send(world, "/help")
        await world.harness.store_raw_setting(world.scope, "texts.overrides", {})
        await press(world, "О проекте")
        assert render("not_found_title") in screen(world)[0]
    finally:
        await world.close()


# Formatting


def test_money_percent_and_spent():
    assert info.rub(0) == "0,00 ₽"
    assert info.rub(123_456_789) == "1 234 567,89 ₽"
    assert info.rub(-150) == "-1,50 ₽"
    assert info.percent_text(10) == "10"
    assert info.percent_text(Decimal("2.50")) == "2,5"
    stats = ProfileStats(subscriptions=1, spent_kop=9_900, spent_stars=0, since=NOW)
    assert info._spent(stats) == "99,00 ₽"
    assert info._spent(replace(stats, spent_stars=21)) == "99,00 ₽, 21 звезда"
    assert info._spent(replace(stats, spent_stars=12)) == "99,00 ₽, 12 звёзд"


def _texts(key, **params):
    return render(key, params)


def test_promo_rewards():
    ctx = SimpleNamespace(texts=_texts)
    assert info.promo_reward(ctx, Promo(code="A", reward_type="percent", percent=15)) == (
        "Скидка 15%"
    )
    fixed = Promo(code="B", reward_type="fixed", amount_kop=10_000)
    assert info.promo_reward(ctx, fixed) == "Скидка 100,00 ₽"
    days = Promo(code="C", reward_type="free_days", reward_days=3, tariff_id="t")
    assert info.promo_reward(ctx, days) == "Бесплатный доступ: 3 дня"


async def test_period_discounts_only_when_every_tariff_agrees():
    async def tariffs(*args):
        return list(groups)

    ctx = SimpleNamespace(
        texts=_texts,
        scope=None,
        customer=SimpleNamespace(id="c"),
        backends=SimpleNamespace(catalog=SimpleNamespace(tariffs=tariffs)),
    )
    groups = TARIFFS
    assert await info._period_discounts(ctx) == render(
        "faq_period_discounts", {"discounts": "3 мес.: 10%; 6 мес.: 15%; 12 мес.: 20%"}
    )
    odd = TariffGroup(
        id="odd",
        title="Odd",
        options=(TariffOption(id="o", days=90, months=3, discount_percent=5),),
    )
    groups = (*TARIFFS, odd)
    assert await info._period_discounts(ctx) == render("faq_period_discounts_none")
