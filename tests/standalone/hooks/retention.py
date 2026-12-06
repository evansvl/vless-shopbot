"""Harness hooks of a held subscription and an open link rotation (row 3.8).

The records are the engine's own: a `retention:<id>` state with its `subscription_cleanup` job,
as `RetentionService._save` keeps it, and a `credential_rotate` job, as
`CustomerOperations.rotate_credentials` queues it. The ports must read them back.
"""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from sunrise_infrastructure.db import Job, Setting, Subscription
from sunrise_infrastructure.retention import (
    ProductionNumericBinding,
    RetentionState,
    UUIDBinding,
)

if TYPE_CHECKING:
    from ..harness import Shop

STATES = ("pending", "in_flight", "review", "archived")
"""Every engine phase that holds a subscription, "unknown" being read as "review"."""


def hold(shop: Shop, subscription_id: str, phase: str) -> None:
    """A retention state of `phase` with its cleanup job (`phase` may also be "canceled" or
    "unknown", which the engine has too)."""
    moment = shop.ctx.clock.now()
    expires = moment - timedelta(days=8)
    done = phase in ("archived", "canceled")
    attempted = (moment - timedelta(hours=1)).isoformat() if phase == "archived" else None
    with shop.ctx.transaction() as session:
        sub = session.get(Subscription, subscription_id)
        assert sub is not None, f"no subscription {subscription_id}"
        job = Job(
            key=f"subscription-cleanup:{subscription_id}:{sub.version}",
            kind="subscription_cleanup",
            account_id=sub.account_id,
            payload={},
            state="done" if done else "pending",
            attempts=1 if attempted else 0,
        )
        session.add(job)
        session.flush()
        state = RetentionState(
            subscription_id=subscription_id,
            owner_id=str(sub.account_id),
            environment=sub.environment,
            panel_host="panel.example.test",
            **_binding(sub),
            target_version=sub.version,
            expires_at=expires.isoformat(),
            deadline=(expires + timedelta(days=7)).isoformat(),
            job_id=job.id,
            phase=phase,
            attempted_at=attempted,
            archived_at=moment.isoformat() if phase == "archived" else None,
            days_after_expiry=7,
        )
        job.payload = state.model_dump()
        session.add(Setting(key="retention:" + subscription_id, value=state.model_dump()))


def rotate(shop: Shop, subscription_id: str, state: str) -> None:
    """A `credential_rotate` job of the subscription in `state`."""
    with shop.ctx.transaction() as session:
        sub = session.get(Subscription, subscription_id)
        assert sub is not None, f"no subscription {subscription_id}"
        session.add(
            Job(
                key=f"credential-rotate:{subscription_id}:example-{state}",
                kind="credential_rotate",
                account_id=sub.account_id,
                payload={
                    "subscription_id": subscription_id,
                    "version": sub.version,
                    "revoke_only_passwords": False,
                },
                state=state,
            )
        )


def _binding(sub: Subscription) -> dict:
    """The panel binding the engine stores for the environment (`RetentionState` checks it)."""
    if sub.environment == "live":
        return {
            "contract": "3.4_id",
            "binding": ProductionNumericBinding(
                user_id=str(sub.panel_user_id or 1),
                origin_nonce="0" * 32,
                short_uuid="synthetic-held",
                username="example_user",
                scope_id="example-scope",
                generation=1,
                uuid=None,
            ),
        }
    return {
        "contract": "2.8_uuid",
        "binding": UUIDBinding(
            uuid="00000000-0000-4000-8000-0000000000aa",
            short_uuid="synthetic-held",
            username="example_user",
        ),
    }


async def hold_subscription(shop: Shop, subscription_id: str, state: str) -> None:
    assert state in STATES, state
    await shop.ctx.run(hold, shop, subscription_id, state)


async def open_rotation(shop: Shop, subscription_id: str, review: bool) -> None:
    await shop.ctx.run(rotate, shop, subscription_id, "review" if review else "pending")
