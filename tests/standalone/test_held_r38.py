"""Row 3.8, commit 4e: standalone maps the engine's hold and link rotation into the core.

`Subscription.retention` comes from the engine's archive marker (`archive:<id>`) and retention
state (`retention:<id>`): held exactly when `fenced_in(include_legacy=False)` holds, an
unreadable record or the engine's "unknown" phase being a review. `Subscription.rotation`
comes from the newest open `credential_rotate` job. A held subscription lists no devices from
the panel and refuses an unlink and a new link at the port; an open rotation hands out no link.
The records are the engine's own (`hold` of test_retention_hold_r38.py). All data is made up.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from core.screens.fixture import LIMITED_SID, Fixture
from core.screens.runner import open_world, play
from sqlalchemy import func, select

from shop_bot.standalone.panel import StandalonePanel
from vless_shopbot_core.errors import Conflict
from vless_shopbot_core.texts import TEXTS
from vless_shopbot_infrastructure.db import Job, Setting
from vless_shopbot_infrastructure.db import Subscription as SubscriptionRow
from vless_shopbot_infrastructure.retention import fenced_in

from .databases import Postgres
from .screens.backend import StandaloneScreens
from .test_retention_hold_r38 import LINK, engine_phase, hold, link

MAPPED = {
    "pending": "pending",
    "in_flight": "in_flight",
    "review": "review",
    "archived": "archived",
    "unknown": "review",
    "canceled": "none",
}
ROTATIONS = {"pending": "pending", "in_flight": "pending", "review": "review", "done": "none"}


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


def db(world):
    return world.harness.shop(world.scope).db


async def subscription(world):
    ports = world.harness.backends(world.scope)
    found = await ports.subscriptions.get(world.scope, world.seeded.customer_id, LIMITED_SID)
    assert found is not None
    return found


def fenced(world) -> bool:
    with db(world).transaction() as session:
        return fenced_in(session, session.get(SubscriptionRow, LIMITED_SID), include_legacy=False)


def rotate(world, state: str) -> None:
    """A `credential_rotate` job as `CustomerOperations.rotate_credentials` queues it."""
    with db(world).transaction() as session:
        sub = session.get(SubscriptionRow, LIMITED_SID)
        session.add(
            Job(
                key=f"credential-rotate:{LIMITED_SID}:example-{state}",
                kind="credential_rotate",
                account_id=sub.account_id,
                payload={"subscription_id": LIMITED_SID, "version": sub.version},
                state=state,
            )
        )


def rotation_jobs(world) -> int:
    with db(world).transaction() as session:
        query = select(func.count()).select_from(Job).where(Job.kind == "credential_rotate")
        return session.scalar(query)


@pytest.mark.parametrize("phase", list(MAPPED))
async def test_retention_follows_the_engine_phase_and_its_fence(world, phase):
    assert (await subscription(world)).retention == "none" and not fenced(world)
    hold(db(world), LIMITED_SID, phase)
    expected = MAPPED[phase]
    assert engine_phase(db(world), LIMITED_SID) == ("none" if phase == "canceled" else phase)
    assert (await subscription(world)).retention == expected
    assert (expected != "none") == fenced(world)


@pytest.mark.parametrize("key", ["retention", "archive"])
async def test_an_unreadable_marker_is_a_review(world, key):
    with db(world).transaction() as session:
        session.add(Setting(key=f"{key}:{LIMITED_SID}", value={"phase": "pending"}))
    assert (await subscription(world)).retention == "review"
    assert fenced(world)


@pytest.mark.parametrize("state", list(ROTATIONS))
async def test_rotation_follows_the_newest_open_job_and_hides_the_link(world, state):
    rotate(world, state)
    assert (await subscription(world)).rotation == ROTATIONS[state]
    assert await link(world) == (LINK if state == "done" else None)


@pytest.mark.parametrize("phase", ["pending", "review", "archived"])
async def test_a_held_subscription_never_asks_the_panel_and_refuses_changes(
    world, monkeypatch, phase
):
    ports = world.harness.backends(world.scope)
    held = await subscription(world)
    hold(db(world), LIMITED_SID, phase)
    asked = []

    async def connection(self):
        asked.append("panel")
        raise AssertionError("the panel is asked for a held subscription")

    monkeypatch.setattr(StandalonePanel, "_connection", connection)
    assert await ports.panel.devices(world.scope, held) == []
    with pytest.raises(Conflict, match="Удаление VPN-подписки"):
        await ports.panel.remove_devices(world.scope, held, ["example-hwid"], False, "tg:x:1")
    cid = world.seeded.customer_id
    store = ports.subscriptions.inner  # the store port under the screens' link-reset stand-in
    with pytest.raises(Conflict, match="Удаление VPN-подписки"):
        await store.request_new_link(world.scope, cid, LIMITED_SID, "tg:x:2")
    assert asked == [] and rotation_jobs(world) == 0


async def test_the_held_card_on_standalone(world):
    hold(db(world), LIMITED_SID, "archived")
    recorded = await play(world, (("send", "/subscriptions"), ("press", "Стандартный")))
    shown = [c for c in recorded[-1]["calls"] if c["method"] in ("send", "edit")][-1]
    assert "Состояние: Архив" in shown["text"], shown["text"]
    assert TEXTS["retention_archived"].default in shown["text"]
    labels = [cell["text"] for row in shown["keyboard"] or [] for cell in row]
    assert not any("Подключить" in label or "Продлить" in label for label in labels), labels


async def test_an_open_rotation_on_standalone_hides_the_reset(world):
    rotate(world, "review")
    recorded = await play(world, (("send", "/subscriptions"), ("press", "Стандартный")))
    shown = [c for c in recorded[-1]["calls"] if c["method"] in ("send", "edit")][-1]
    assert TEXTS["rotation_review"].default in shown["text"], shown["text"]
    labels = [cell["text"] for row in shown["keyboard"] or [] for cell in row]
    assert not any("Сбросить ссылку" in label for label in labels), labels


async def test_a_held_subscription_the_panel_does_not_know_gets_no_sync_either(world):
    """Without a panel user a new link is only a sync request; a held subscription gets none."""
    with db(world).transaction() as session:
        sub = session.get(SubscriptionRow, LIMITED_SID)
        sub.panel_user_id = sub.panel_uuid = None
    hold(db(world), LIMITED_SID, "archived")
    with db(world).transaction() as session:
        jobs = session.scalar(select(func.count()).select_from(Job))
    store = world.harness.backends(world.scope).subscriptions.inner
    cid = world.seeded.customer_id
    with pytest.raises(Conflict, match="Удаление VPN-подписки"):
        await store.request_new_link(world.scope, cid, LIMITED_SID, "tg:x:3")
    with db(world).transaction() as session:
        assert session.scalar(select(func.count()).select_from(Job)) == jobs
