"""A subscription the engine holds for panel deletion gives no link and sells nothing (row 3.8).

The old bot hid the connection link and refused the target's paid actions while the engine's
retention marker (`retention:<id>`, phases pending, in_flight, unknown, review, archived) or an
archive marker (`archive:<id>`) held the subscription: the engine's dashboard drops the link of
such a subscription (`Commerce.dashboard`, `retention_state != "none"`) and its
`connection_instructions` refuses to read it (`fenced_in`). The core screens ask the store for
the link, so the standalone store must not hand it out either.

The retention states are written as the engine's `RetentionService` writes them (a valid
`RetentionState` with its cleanup job), and the engine's own projection confirms each phase.
A canceled deletion holds nothing. All data is made up.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import pytest
from core.screens.fixture import LIMITED_SID, NOW, SUBSCRIPTIONS, Fixture
from core.screens.runner import ERROR_TITLE, MERCHANT, open_world, play
from core.screens.scenarios import CHECKOUT
from sqlalchemy import func, select

from vless_shopbot_core.texts import TEXTS
from vless_shopbot_infrastructure.commerce import Commerce
from vless_shopbot_infrastructure.db import Job, Order, Setting
from vless_shopbot_infrastructure.db import Subscription as SubscriptionRow
from vless_shopbot_infrastructure.retention import RetentionState, UUIDBinding

from .databases import Postgres
from .screens.backend import StandaloneScreens

HELD = ("pending", "in_flight", "unknown", "review", "archived")
LINK = next(seed.url for seed in SUBSCRIPTIONS if seed.id == LIMITED_SID)


@pytest.fixture
def standalone_screens(standalone_postgres: Postgres) -> Iterator[StandaloneScreens]:
    backend = StandaloneScreens(standalone_postgres)
    try:
        yield backend
    finally:
        backend.close()


@pytest.fixture
async def world(standalone_screens):
    opened = await open_world(standalone_screens, Fixture())
    try:
        yield opened
    finally:
        await opened.close()


def hold(db, sid: str, phase: str) -> None:
    """A retention state of `phase` with its cleanup job, as `RetentionService._save` keeps it."""
    expires = NOW - timedelta(days=8)
    done = phase in ("archived", "canceled")
    attempted = (NOW - timedelta(hours=1)).isoformat() if phase == "archived" else None
    with db.transaction() as session:
        sub = session.get(SubscriptionRow, sid)
        job = Job(
            key=f"subscription-cleanup:{sid}:{sub.version}",
            kind="subscription_cleanup",
            account_id=sub.account_id,
            payload={},
            state="done" if done else "pending",
            attempts=1 if attempted else 0,
        )
        session.add(job)
        session.flush()
        state = RetentionState(
            subscription_id=sid,
            owner_id=str(sub.account_id),
            environment=sub.environment,
            contract="2.8_uuid",
            panel_host="panel.example.test",
            binding=UUIDBinding(
                uuid="00000000-0000-4000-8000-0000000000aa",
                short_uuid="synthetic-limited",
                username="example_user",
            ),
            target_version=sub.version,
            expires_at=expires.isoformat(),
            deadline=(expires + timedelta(days=7)).isoformat(),
            job_id=job.id,
            phase=phase,
            attempted_at=attempted,
            archived_at=NOW.isoformat() if phase == "archived" else None,
            days_after_expiry=7,
        )
        job.payload = state.model_dump()
        session.add(Setting(key="retention:" + sid, value=state.model_dump()))


def engine_phase(db, sid: str) -> str:
    """The engine's own reading of the marker (`RetentionService.projection_in`)."""
    with db.transaction() as session:
        sub = session.get(SubscriptionRow, sid)
        return Commerce(db, local_test=True).retention.projection_in(session, sub)[
            "retention_state"
        ]


def orders(db) -> int:
    with db.transaction() as session:
        return session.scalar(select(func.count()).select_from(Order))


async def link(world) -> str | None:
    ports = world.harness.backends(world.scope)
    cid = world.seeded.customer_id
    return (await ports.subscriptions.connection(world.scope, cid, LIMITED_SID)).url


@pytest.mark.parametrize("phase", HELD)
async def test_a_held_subscription_gives_no_link(world, phase):
    db = world.harness.shop(world.scope).db
    assert await link(world) == LINK
    hold(db, LIMITED_SID, phase)
    assert engine_phase(db, LIMITED_SID) == phase
    assert await link(world) is None


@pytest.mark.parametrize("key", ["retention", "archive"])
async def test_an_unreadable_marker_also_holds_the_link(world, key):
    """A marker the engine cannot read is a review (`fenced_in`), not a released link."""
    db = world.harness.shop(world.scope).db
    with db.transaction() as session:
        session.add(Setting(key=f"{key}:{LIMITED_SID}", value={"phase": "pending"}))
    assert await link(world) is None


async def test_a_canceled_deletion_keeps_the_link(world):
    db = world.harness.shop(world.scope).db
    hold(db, LIMITED_SID, "canceled")
    assert engine_phase(db, LIMITED_SID) == "none"
    assert await link(world) == LINK


def screens(recorded: list[dict]) -> list[dict]:
    return [c for step in recorded for c in step["calls"] if c["method"] in ("send", "edit")]


def urls(call: dict) -> list[str]:
    return [cell["url"] for row in call.get("keyboard") or [] for cell in row if cell.get("url")]


CARD = (("send", "/subscriptions"), ("press", "Стандартный"))


async def test_connect_and_qr_of_a_held_subscription_show_no_link(world):
    db = world.harness.shop(world.scope).db
    before = screens(await play(world, (*CARD, ("press", "Подключить"))))[-1]
    assert LINK in before["text"] and LINK in urls(before)
    hold(db, LIMITED_SID, "unknown")
    # The QR button of the connect screen drawn before the hold.
    recorded = await play(world, (("press", "QR"),), errors=True)
    calls = [c for step in recorded for c in step["calls"]]
    assert not any(c["method"] == "photo" for c in calls), calls
    assert not any(LINK in (c.get("text") or "") for c in calls)
    # The «Подключить» of the card drawn before the hold (4d: the held card has none).
    after = screens(await play(world, (("repeat", "Подключить"),)))[-1]
    assert LINK not in after["text"] and LINK not in urls(after)
    assert "Ссылка пока недоступна" in after["text"]
    assert not any("QR" in cell["text"] for row in after["keyboard"] for cell in row)
    card = screens(await play(world, CARD))[-1]
    labels = [cell["text"] for row in card["keyboard"] for cell in row]
    assert not any("Подключить" in label for label in labels), labels


@pytest.mark.parametrize(
    "path",
    [
        ("Продлить", "1 месяц", "Продолжить", "Platega"),
        ("Докупить", "Продолжить"),
        ("Повысить", "Универсальный"),
    ],
    ids=["renew", "extra_devices", "upgrade"],
)
async def test_a_held_subscription_is_not_sold(world, path):
    db = world.harness.shop(world.scope).db
    await play(world, CARD)
    hold(db, LIMITED_SID, "pending")
    # The button of the card drawn before the hold (4d: the held card has none of them) leads
    # to the held card at once (review of 578503e); the port's own refusal is the contract
    # `held_subscription_offers_nothing`.
    recorded = await play(world, (("repeat", path[0]),), errors=True)
    shown = screens(recorded)[-1]
    assert ERROR_TITLE not in shown["text"], shown["text"]
    assert TEXTS["retention_pending"].default in shown["text"], shown["text"]
    assert not any(label in str(shown["keyboard"]) for label in path[1:]), shown["keyboard"]
    assert orders(db) == 0


async def test_an_archived_subscription_leaves_a_new_purchase_open(world):
    """The old card said «Можно оформить новую подписку»: the deleted one blocks no new order."""
    db = world.harness.shop(world.scope).db
    hold(db, LIMITED_SID, "archived")
    recorded = await play(world, (*CHECKOUT, ("press", MERCHANT), ("press", "Создать заказ")))
    assert ERROR_TITLE not in screens(recorded)[-1]["text"]
    assert orders(db) == 1
    with db.transaction() as session:
        order = session.scalar(select(Order))
        assert order.subscription_id is None  # a new subscription, not the archived one
