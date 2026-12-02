"""The data of the stage 0 snapshots (`SnapshotCommerce` in tests/test_screen_snapshots.py),
seeded into the core ports of any backend.

The old fixture is a dict-shaped fake of the engine; the core speaks `ShopSettings`, tariffs,
`Subscription` and the contract harness. `seed` puts the same shop into a backend through
`ScreenBackend`: what a port or a `contracts.Harness` hook can write is written the same way on
every backend; only tariffs, documents, subscriptions and the latest payment need a few lines
per backend. What the core cannot express yet is returned as a gap, never silently dropped
(README.md, "Fixture mapping").
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

from vless_shopbot_core.models import (
    DeviceTerms,
    LegalDocument,
    LegalSet,
    Promo,
    ShopScope,
    Subscription,
    TariffGroup,
    TariffOption,
    TgUser,
)
from vless_shopbot_core.ports import Backends
from vless_shopbot_core.testing.contracts import Harness
from vless_shopbot_core.testing.fakes import MemoryHarness, MemoryPlatform

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
"""The frozen clock of the snapshots."""
UID = 101
"""Telegram id of the customer who plays every scenario."""
FIRST_NAME = "Тест"
BOT_USERNAME = "example_vpn_bot"
BRAND = "Example VPN"
ABOUT_TEXT = "Example VPN: синтетический сервис для снимков экранов."
SUPPORT_TEXT = "Пишите в поддержку Example VPN, ответим в течение дня."
LIMITED_SID = "9007199254740997"
SECOND_SID = "9007199254740998"
PROMO_CODE = "WELCOME10"
LEGAL_URLS = {"terms": "https://example.test/offer", "policy": "https://example.test/privacy"}

# Periods of every tariff in the snapshots: (days, months, discount %), priced from the monthly
# price as the engine does (99.00 a month: 99.00, 267.30, 504.90, 950.40).
PERIODS = ((30, 1, 0), (90, 3, 10), (180, 6, 15), (365, 12, 20))
STARS_RATE_KOP = 150  # settings.payments.stars_rate 1.5 ₽ per star


def _option(tariff_id: str, monthly_kop: int, days: int, months: int, discount: int):
    price = monthly_kop * months * (100 - discount) // 100
    return TariffOption(
        id=f"{tariff_id}-{days}",
        days=days,
        months=months,
        discount_percent=discount,
        price_kop=price,
        price_stars=-(-price // STARS_RATE_KOP),
    )


def _tariff(id: str, title: str, description: str, tier: int, monthly_kop: int) -> TariffGroup:
    return TariffGroup(
        id=id,
        title=title,
        description=description,
        options=tuple(_option(id, monthly_kop, *period) for period in PERIODS),
        devices=DeviceTerms(included=4, extra_price_kop=5_000),
        tier_level=tier,
    )


TARIFFS = (
    _tariff("standard", "Стандартный", "Приватный доступ", 1, 9_900),
    _tariff("universal", "Универсальный", "Дополнительные способы подключения", 2, 24_900),
)
"""`products` of `FakeCommerce` with the periods `SnapshotCommerce` gives every product."""


@dataclass(frozen=True)
class SubscriptionSeed:
    """One subscription of the customer, as `SnapshotCommerce.subscriptions` lists it."""

    id: str
    tariff_id: str
    name: str
    expires_at: datetime
    device_limit: int
    url: str


SUBSCRIPTIONS = (
    SubscriptionSeed(
        LIMITED_SID,
        "standard",
        "Стандартный",
        datetime(2027, 1, 15, 12, 0, tzinfo=UTC),
        3,
        "https://vpn.example.test/sub/synthetic-limited",
    ),
    SubscriptionSeed(
        SECOND_SID,
        "universal",
        "Для семьи",
        datetime(2026, 12, 4, 12, 0, tzinfo=UTC),
        0,
        "https://vpn.example.test/sub/synthetic-family",
    ),
)
DEVICES = ((LIMITED_SID, "d1-phone"), (LIMITED_SID, "d2-laptop"))
"""`PanelOperations.devices` (Телефон, Ноутбук) of the limited subscription, by HWID."""


FIXTURE_GAPS = (
    "payment methods: only `card`; crypto (5 % discount) and xRocket (unavailable) have no core"
    " counterpart",
    "subscription names: the core shows the tariff title, «Для семьи» has no field",
    "traffic of the limited subscription (5 of 100 GiB) has no core field",
    "device names (Телефон, Ноутбук): the panel lists devices by HWID and platform",
    "bonus balance 20.00 and referral stats (2 invited, 40.00 earned) are not seeded",
    "trial device limit: the core gives the lowest tariff's included devices, the old fake 1",
)
"""Data of `SnapshotCommerce` the core cannot express on any backend; README.md lists them too.
A screen row whose scenario shows one of them declares a deviation."""


@dataclass(frozen=True)
class Fixture:
    """A variant of the shop: the `prepare` functions of the old scenarios as flags."""

    subscriptions: bool = True  # no_subscriptions, trial_only, sales_closed: False
    trial: bool = False  # with_trial, trial_only
    legal_accepted: bool = True  # legal_pending: False
    sales_open: bool = True  # sales_closed: False
    unlink_blocked: bool = False  # unlink_blocked


@dataclass
class Seeded:
    """What `seed` made: the customer, and what the backend could not express (gaps)."""

    scope: ShopScope
    customer_id: str
    subscription_ids: list[str] = field(default_factory=list)
    gaps: list[str] = field(default_factory=list)


class ScreenBackend(Protocol):
    """The few backend-specific steps of the snapshot shop; the rest goes through `harness`."""

    harness: Harness

    async def new_shop(self) -> ShopScope:
        """A new standard shop whose clock stands at `NOW` and whose tariffs are `TARIFFS`."""
        ...

    async def set_legal(self, s: ShopScope, urls: dict[str, str]) -> None:
        """Published documents version 1 at these URLs (`terms`, `policy`)."""
        ...

    async def add_subscription(
        self, s: ShopScope, customer_id: str, sub: SubscriptionSeed
    ) -> str | None:
        """Stores the subscription; returns why it could not, or None."""
        ...

    async def latest_payment_id(self, s: ShopScope) -> str | None:
        """The id of the payment opened last in the shop."""
        ...

    def close(self) -> None: ...


async def seed(backend: ScreenBackend, fixture: Fixture) -> Seeded:
    """A new shop with the data of `SnapshotCommerce` in the variant `fixture`."""
    harness = backend.harness
    scope = await backend.new_shop()
    for path, value in (
        ("brand.name", BRAND),
        ("trial.days", 3 if fixture.trial else 0),
        ("texts.overrides", {"about": ABOUT_TEXT, "support_text": SUPPORT_TEXT}),
        ("payments.methods", {"card": True}),
    ):
        await harness.store_raw_setting(scope, path, value)
    await backend.set_legal(scope, LEGAL_URLS)
    backends = harness.backends(scope)
    customer = await backends.customers.touch(scope, TgUser(id=UID, first_name=FIRST_NAME), None)
    seeded = Seeded(scope, customer.id)
    if fixture.legal_accepted:
        docs = await backends.legal.current(scope)
        assert docs is not None
        await backends.customers.accept_terms(scope, customer.id, docs)
    if fixture.subscriptions:
        for sub in SUBSCRIPTIONS:
            refused = await backend.add_subscription(scope, customer.id, sub)
            if refused:
                seeded.gaps.append(f"subscription {sub.id}: {refused}")
            else:
                seeded.subscription_ids.append(sub.id)
        for sid, hwid in DEVICES:
            if sid in seeded.subscription_ids:
                await harness.add_device(scope, sid, hwid)
    await harness.add_promo(scope, Promo(code=PROMO_CODE, reward_type="percent", percent=10))
    if not fixture.sales_open:
        await harness.close_sales(scope)
    if fixture.unlink_blocked:
        seeded.gaps.append("unlink_blocked: no core setting yet, row 3.3 maps it")
    return seeded


async def verify_seed(backends: Backends, seeded: Seeded) -> None:
    """Checks through the ports that a shop seeded with `Fixture(trial=True)` holds the data."""
    s, cid = seeded.scope, seeded.customer_id
    tariffs = await backends.catalog.tariffs(s, cid, "new", None)
    assert [t.title for t in tariffs] == ["Стандартный", "Универсальный"]
    assert [o.price_kop for o in tariffs[0].options] == [9_900, 26_730, 50_490, 95_040]
    subs = {sub.id: sub for sub in await backends.subscriptions.list(s, cid)}
    # The standalone store lists one subscription per customer until stage 3 (plan 10.14 item 1).
    assert LIMITED_SID in subs and set(subs) <= set(seeded.subscription_ids)
    limited = subs[LIMITED_SID]
    assert (limited.tariff_title, limited.device_limit) == ("Стандартный", 3)
    assert limited.expires_at == SUBSCRIPTIONS[0].expires_at
    link = await backends.subscriptions.connection(s, cid, LIMITED_SID)
    assert link.url == SUBSCRIPTIONS[0].url
    docs = await backends.legal.current(s)
    assert docs is not None
    assert (docs.terms.url, docs.policy.url) == (LEGAL_URLS["terms"], LEGAL_URLS["policy"])
    loaded = await backends.settings.load(s)
    assert loaded.warnings == (), loaded.warnings
    assert loaded.settings.brand.name == BRAND
    assert loaded.settings.trial.days == 3
    assert loaded.settings.texts.overrides == {"about": ABOUT_TEXT, "support_text": SUPPORT_TEXT}
    assert backends.clock.now() == NOW


class MemoryScreens:
    """`ScreenBackend` over `MemoryPlatform`."""

    def __init__(self) -> None:
        self.platform = MemoryPlatform(now=NOW, tariffs=TARIFFS)
        self.harness = MemoryHarness(self.platform)

    async def new_shop(self) -> ShopScope:
        return self.platform.add_shop()

    async def set_legal(self, s: ShopScope, urls: dict[str, str]) -> None:
        def document(kind: str) -> LegalDocument:
            return LegalDocument(
                id=f"{kind}-v1",
                kind=kind,  # type: ignore[arg-type]
                version=1,
                template_version=None,
                conditions_hash=f"{kind}-snapshot",
                url=urls[kind],
                effective_at=NOW,
            )

        self.platform.state(s).legal = LegalSet(terms=document("terms"), policy=document("policy"))

    async def add_subscription(
        self, s: ShopScope, customer_id: str, sub: SubscriptionSeed
    ) -> str | None:
        state = self.platform.state(s)
        tariff = next(t for t in state.tariffs if t.id == sub.tariff_id)
        included = tariff.devices.included
        state.subscriptions[sub.id] = (
            customer_id,
            Subscription(
                id=sub.id,
                seq=len(state.subscriptions) + 1,
                status="active",
                is_trial=False,
                started_at=NOW,
                expires_at=sub.expires_at,
                tariff_id=tariff.id,
                tariff_title=tariff.title,
                device_limit=sub.device_limit,
                extra_devices=max(0, sub.device_limit - included) if sub.device_limit else 0,
            ),
        )
        state.links[sub.id] = sub.url
        return None

    async def latest_payment_id(self, s: ShopScope) -> str | None:
        return next(reversed(self.platform.state(s).payments), None)

    def close(self) -> None:
        pass
