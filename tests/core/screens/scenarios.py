"""The 18 scenarios of tests/test_screen_snapshots.py for the core app, with their plan rows.

Steps and variants are the old ones (`SCENARIOS` there); `do` actions work on the backend
through `World` instead of the old fakes. `rows` names the plan rows (plan 8, stage 3) whose
screens the scenario walks through. A scenario is pending until every module of its rows is in
`vless_shopbot_core.bot.SCREEN_MODULES`; from then on it runs on memory and on standalone and
must match its snapshot up to the deviations in deviations.toml (README.md).
"""

from __future__ import annotations

from dataclasses import dataclass

from vless_shopbot_core.bot import SCREEN_MODULES

from .fixture import LIMITED_SID, Fixture
from .runner import MERCHANT, Step, World

ROW_MODULES: dict[str, tuple[str, ...]] = {
    "3.2": ("start",),
    "3.3": ("subscriptions",),
    "3.4": ("purchase",),
    "3.5": ("payments",),
    "3.6": ("info", "promo"),
    "3.11": ("referrals",),
}
"""Screen modules each row adds to `SCREEN_MODULES` (plan 8, column "Файлы")."""

RENAMED: dict[str, str] = {
    "Принимаю условия": "Принять",  # row 3.2
    "Мои подписки": "Подписки",  # row 3.2, pressed in a scenario of row 3.3
    "Сбросить ссылку": "Перевыпустить ссылку",  # row 3.3
    "Подтвердить сброс": "Подтвердить перевыпуск",  # row 3.3
    "Звёзды Telegram": "Telegram Stars",  # row 3.4, spec 8.3
}
"""Button labels renamed by the owner (plan 10.14 п. 6): a step presses the new label, the
snapshot names the step with the old one, and the scenario declares `steps[i].step`."""

STAND_INS: dict[str, str] = {
    MERCHANT: "Банковская карта",  # the shop's first link method, named by the backend
    "Продолжить": "Без бонусов",  # row 3.4: the device step in place of the bonus step
}
"""Steps that press another button in place of the snapshot's step; the snapshot names it
with the label on the right. A different recorded step is declared as `steps[i].step`."""


@dataclass(frozen=True)
class Scenario:
    name: str
    steps: tuple[Step, ...]
    rows: tuple[str, ...]
    fixture: Fixture = Fixture()
    errors: bool = False
    """The scenario expects an error screen (the old `errors` flag)."""

    @property
    def modules(self) -> tuple[str, ...]:
        return tuple(module for row in self.rows for module in ROW_MODULES[row])

    @property
    def missing(self) -> tuple[str, ...]:
        """Screen modules not in `SCREEN_MODULES` yet; empty when the scenario runs."""
        return tuple(module for module in self.modules if module not in SCREEN_MODULES)

    @property
    def pending(self) -> bool:
        return bool(self.missing)


async def mark_order_paid(world: World) -> None:
    """The provider reports the last payment of the shop as paid and its webhook runs
    `payment.check` (spec 4.5), which records it (old: the order is paid)."""
    payment_id = await world.backend.latest_payment_id(world.scope)
    assert payment_id is not None, "no payment to mark paid"
    await world.harness.provider_paid(world.scope, payment_id)
    backends = world.harness.backends(world.scope)
    check = await backends.merchant.request_check(world.scope, payment_id)
    assert check.status == "paid", check


NO_SUBSCRIPTIONS = Fixture(subscriptions=False)
CHECKOUT: tuple[Step, ...] = (
    ("send", "/start"),
    ("press", "Каталог"),
    ("press", "Стандартный"),
    ("press", "1 месяц"),
    # Row 3.4: the device step (spec 3.3) takes the place of «Без бонусов», whose step the core
    # skips without bonuses (`FIXTURE_GAPS`): the later steps keep their snapshot indices.
    ("press", "Продолжить"),
)

_ALL = (
    Scenario(
        "start_legal",
        (("send", "/start"), ("press", "Принимаю условия")),
        ("3.2",),
        Fixture(legal_accepted=False),
    ),
    Scenario("main_menu", (("send", "/start"),), ("3.2",)),
    Scenario("main_menu_trial", (("send", "/start"),), ("3.2",), Fixture(trial=True)),
    # The old snapshot records an error of adapter.py after the trial is given.
    Scenario(
        "trial",
        (("send", "/start"), ("press", "Пробный период")),
        ("3.2", "3.3"),
        Fixture(subscriptions=False, trial=True),
    ),
    Scenario(
        "catalog",
        (("send", "/start"), ("press", "Каталог"), ("press", "Стандартный")),
        ("3.2", "3.4"),
        NO_SUBSCRIPTIONS,
    ),
    Scenario(
        "catalog_closed",
        (("send", "/start"), ("press", "Каталог")),
        ("3.2", "3.4"),
        Fixture(subscriptions=False, sales_open=False),
    ),
    Scenario(
        "checkout",
        (*CHECKOUT, ("press", MERCHANT), ("press", "Создать заказ")),
        ("3.2", "3.4", "3.5"),
        NO_SUBSCRIPTIONS,
    ),
    Scenario(
        "checkout_paid",
        (
            *CHECKOUT,
            ("press", MERCHANT),
            ("press", "Создать заказ"),
            ("do", mark_order_paid),
            ("repeat", "Создать заказ"),
        ),
        ("3.2", "3.4", "3.5"),
        NO_SUBSCRIPTIONS,
    ),
    Scenario(
        "checkout_stars",
        (*CHECKOUT, ("press", "Звёзды Telegram"), ("press", "Создать заказ")),
        ("3.2", "3.4", "3.5"),
        NO_SUBSCRIPTIONS,
    ),
    Scenario(
        "subscriptions",
        (
            ("send", "/start"),
            ("press", "Мои подписки"),
            ("press", "Стандартный"),
            ("press", "Подключить подписку"),
            ("press", "QR-код подключения"),
        ),
        ("3.2", "3.3"),
    ),
    Scenario(
        "devices",
        (
            ("send", "/subscriptions"),
            ("press", "Стандартный"),
            ("press", "Устройства"),
            ("press", "Отключить: Телефон"),
            ("press", "Подтвердить отключение"),
            ("press", "Обновить статус"),
            ("press", "Сбросить ссылку"),
            ("press", "Подтвердить сброс"),
            ("press", "Обновить статус"),
        ),
        ("3.3",),
    ),
    Scenario(
        "devices_unlink_blocked",
        (
            ("send", "/subscriptions"),
            ("press", "Стандартный"),
            ("press", "Устройства"),
            ("press", "Отключить: Телефон"),
            ("press", "Подтвердить отключение"),
        ),
        ("3.3",),
        Fixture(unlink_blocked=True),
        errors=True,
    ),
    Scenario("renewal_reminder", (("callback", "notice:renew:" + LIMITED_SID),), ("3.4",)),
    Scenario("profile", (("send", "/start"), ("press", "Профиль")), ("3.2", "3.6")),
    # The «Бонусы» section with the referral screen is row 3.11 (row 3.6 leaves it out).
    Scenario(
        "bonuses_referral",
        (("send", "/start"), ("press", "Бонусы"), ("press", "Реферальная система")),
        ("3.2", "3.11"),
    ),
    Scenario(
        "promo",
        (
            ("send", "/start"),
            ("press", "Промокод"),
            ("send", "WELCOME10"),
            ("press", "Главное меню"),
        ),
        ("3.2", "3.6"),
    ),
    # «Поддержка» becomes tickets in row 3.6a: that row declares its deviation.
    Scenario(
        "help",
        (
            ("send", "/start"),
            ("press", "FAQ"),
            ("press", "Промокоды и скидки"),
            ("press", "Назад"),
            ("press", "О проекте"),
            ("press", "Назад"),
            ("press", "Поддержка"),
        ),
        ("3.2", "3.6"),
    ),
    # An unknown button: the main menu in its place, as the old bot (row 3.2, `ScreenDeps.last`).
    Scenario("stale_menu", (("callback", "s:expired"),), ("3.2",)),
)

SCENARIOS: dict[str, Scenario] = {scenario.name: scenario for scenario in _ALL}
