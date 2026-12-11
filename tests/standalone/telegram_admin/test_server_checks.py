"""The server refuses every mutating call of the Telegram admin by itself (row 3.7 review, T1).

The buttons hide what an admin may not do; these tests call `BotAdmin` and the standalone
`Admin` directly, as a customer (no admin role) and as an admin who is not the owner for the
owner-only calls. Each call is refused with a permission error and writes no row in any
table. Also: the permission check comes before the validation of the payload, the device
moderation checks the actor again inside its own transaction, and a gift is 1 to 3660 days.

Promo save and delete check the actor twice in one transaction (`_bot_actor`, then the
capability in `Admin.audit`); removing either check alone changes nothing observable.

`SupportInbox` (ticket answer and close) takes no actor: it is the web panel's inbox, and the
Telegram admin calls `authorize_admin(actor, "messages_write")` before it (`test_tickets.py`).
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from shop_bot.db.settings import update_setting
from vless_shopbot_core.errors import DomainError
from vless_shopbot_infrastructure.db import Account, Product

from .drafts import snapshot
from .test_identity import OWNER, SECOND, STRANGER, Admin, message

PRODUCT = "example-check"
REASON = "Пример причины"
NODES = [{"type": "text", "text": "Пример"}]
DENIED = {"not_found", "staff_permission_denied"}


@pytest.fixture
async def world(running_installation, monkeypatch):
    admin = Admin(running_installation, monkeypatch)
    with admin.runtime.db.transaction() as session:
        session.add(
            Product(
                id=PRODUCT,
                code=PRODUCT,
                name="Проверочный",
                tier_level=0,
                price=150,
                currency="RUB",
                included_devices=1,
                internal_squad_uuid="00000000-0000-4000-8000-00000000c004",
            )
        )
    for uid in (OWNER, SECOND, STRANGER, 777_002):
        await admin.feed(message("/start", uid))
    with admin.runtime.db.transaction() as session:
        admin.ids = {
            uid: session.scalar(select(Account.id).where(Account.telegram_id == uid))
            for uid in (OWNER, SECOND, STRANGER, 777_002)
        }
    real = admin.console.real
    job = real.bot_broadcast_create(admin.ids[OWNER], NODES, REASON, confirmed=True)
    admin.job = job.get("id") if isinstance(job, dict) else job
    admin.runtime.admin.save_bot_promo(
        admin.ids[OWNER], {"code": "EXAMPLE", "percent": "10"}, REASON
    )
    try:
        yield admin
    finally:
        await admin.close()


def calls(world):
    """Every mutating call the Telegram admin makes: (name, call(actor), owner only)."""
    real, admin, target = world.console.real, world.runtime.admin, world.ids[777_002]
    return {
        "bot_grant": (
            lambda a: real.bot_grant(a, target, PRODUCT, 30, "k-grant", REASON, confirmed=True),
            True,
        ),
        "bot_message": (
            lambda a: real.bot_message(a, target, NODES, "k-message", REASON, confirmed=True),
            False,
        ),
        "bot_user_moderate": (
            lambda a: real.bot_user_moderate(a, target, "warn", REASON, "k-mod", confirmed=True),
            False,
        ),
        "bot_broadcast_create": (
            lambda a: real.bot_broadcast_create(a, NODES, REASON, confirmed=True, request_key="k"),
            False,
        ),
        "bot_broadcast_start": (
            lambda a: real.bot_broadcast_start(a, world.job, REASON, confirmed=True),
            False,
        ),
        "bot_broadcast_stop": (
            lambda a: real.bot_broadcast_stop(a, world.job, REASON, confirmed=True),
            False,
        ),
        "bot_utm_create": (
            lambda a: real.bot_utm_create(
                a,
                {"name": "n", "source": "s", "medium": "m", "campaign": "c"},
                REASON,
                confirmed=True,
                request_key="k-utm",
            ),
            False,
        ),
        "save_bot_promo": (
            lambda a: admin.save_bot_promo(a, {"code": "OTHER", "percent": "5"}, REASON),
            False,
        ),
        "delete_bot_promo": (lambda a: admin.delete_bot_promo(a, "EXAMPLE", REASON), False),
    }


NAMES = [
    "bot_grant",
    "bot_message",
    "bot_user_moderate",
    "bot_broadcast_create",
    "bot_broadcast_start",
    "bot_broadcast_stop",
    "bot_utm_create",
    "save_bot_promo",
    "delete_bot_promo",
]


def refused(world, call, actor):
    before = snapshot(world.runtime)
    with pytest.raises(DomainError) as error:
        call(actor)
    assert error.value.code in DENIED
    assert snapshot(world.runtime) == before


@pytest.mark.parametrize("name", NAMES)
async def test_a_customer_is_refused_every_mutating_call(world, name):
    call, _ = calls(world)[name]
    refused(world, call, world.ids[STRANGER])


@pytest.mark.parametrize("name", [n for n in NAMES if n == "bot_grant"])
async def test_an_admin_who_is_not_the_owner_is_refused_owner_calls(world, name):
    call, owner_only = calls(world)[name]
    assert owner_only
    refused(world, call, world.ids[SECOND])


@pytest.mark.parametrize(
    "call",
    [
        lambda real, a, t: real.bot_grant(a, t, PRODUCT, 0, "k", REASON, confirmed=True),
        lambda real, a, t: real.bot_user_moderate(a, t, "bogus", REASON, "k", confirmed=True),
        lambda real, a, t: real.bot_message(a, t, [], "k", REASON, confirmed=True),
        lambda real, a, t: real.bot_utm_create(a, {}, REASON, confirmed=True),
    ],
    ids=["grant", "moderate", "message", "utm"],
)
async def test_the_permission_check_comes_before_the_payload_check(world, call):
    """A customer learns nothing about the payload: an invalid one is refused as forbidden."""
    refused(world, lambda a: call(world.console.real, a, world.ids[777_002]), world.ids[STRANGER])


async def test_a_gift_by_the_non_owner_with_bad_days_is_refused_as_forbidden(world):
    refused(
        world,
        lambda a: world.console.real.bot_grant(
            a, world.ids[777_002], PRODUCT, 0, "k", REASON, confirmed=True
        ),
        world.ids[SECOND],
    )


async def test_moderation_checks_the_admin_again_inside_its_transaction(world, monkeypatch):
    """An admin removed between the first check and the write is refused by the write."""
    real = world.console.real
    first = real._mutation

    def then_removed(*args, **kwargs):
        first(*args, **kwargs)
        update_setting("admin_telegram_id", str(OWNER))

    monkeypatch.setattr(real, "_mutation", then_removed)
    refused(
        world,
        lambda a: real.bot_user_moderate(
            a, world.ids[777_002], "warn", REASON, "k-late", confirmed=True
        ),
        world.ids[SECOND],
    )


@pytest.mark.parametrize("days", [0, -1, 3661, True, 30.0, "30", None])
async def test_the_server_grants_1_to_3660_days_only(world, days):
    before = snapshot(world.runtime)
    with pytest.raises(DomainError) as error:
        world.console.real.bot_grant(
            world.ids[OWNER], world.ids[777_002], PRODUCT, days, "k-days", REASON, confirmed=True
        )
    assert error.value.code == "grant_invalid" and snapshot(world.runtime) == before


@pytest.mark.parametrize("days", [1, 3660])
async def test_the_day_limits_themselves_are_granted(world, days):
    result = world.console.real.bot_grant(
        world.ids[OWNER], world.ids[777_002], PRODUCT, days, f"k-{days}", REASON, confirmed=True
    )
    assert result
