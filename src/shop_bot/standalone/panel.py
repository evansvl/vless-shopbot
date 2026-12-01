"""Standalone `PanelBackend` over the installation's Remnawave panel (plan 3.3 row 2.4).

- `request_sync` queues a legacy `provision` job of `v5_jobs`, the one `Provisioning.run_jobs`
  applies with the absolute `expireAt` and the read-back check (`panel_v3.py`). It does what the
  owner's «Синхронизировать» does (`Admin`, `subscription_operation`): the subscription version
  goes up and the job carries `Commerce._provision_payload` for that version, which supersedes
  older queued jobs. While a job for the current version is still queued, a repeat changes
  nothing, so the call can be repeated (plan 7.2).
- `devices` and `remove_device` call the panel directly, like hosted does (spec 5.6):
  `GET hwid/devices/{userId}` and `POST hwid/devices/delete`, through the request and inventory
  checks of `RemnawaveV3`. Only a subscription with a device limit has devices to show.

Panel address and token come from `install.panel` of the settings port (row 2.1); the HTTP
transport is `ctx.panel_transport`. The provisioning payload needs the installation's live
`Commerce`, shared as `ctx.extra["store.commerce"]` (row 2.2); without it `request_sync` raises
`PanelConfigurationError`. Row 2.5 adds panel names of new users and renaming here.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import select

from sunrise_infrastructure.db import Job, Subscription
from sunrise_infrastructure.panel import PanelMissing, PanelReview, PanelUnavailable, RemnawaveTest
from sunrise_infrastructure.panel_v3 import RemnawaveV3, instant
from vless_shopbot_core.errors import DomainError, NotFound, TemporaryFailure
from vless_shopbot_core.models import Device, ShopScope
from vless_shopbot_core.models import Subscription as CoreSubscription

from .context import StandaloneContext
from .jobs import check_scope, temporary_errors

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

__all__ = [
    "PanelConfigurationError",
    "PanelConnection",
    "StandalonePanel",
    "make",
    "queued_sync",
    "request_sync_in",
]

COMMERCE_KEY = "store.commerce"
"""`ctx.extra` key of the installation's `Commerce`, shared by the store module (row 2.2)."""
CLIENT_KEY = "panel.client"
SYNC_KINDS = ("provision", "credential_rotate")
"""Legacy jobs that bring a subscription in line with the panel."""
LIVE_STATES = ("pending", "in_flight")
UNKNOWN_DEVICE = "Устройство"
"""The name `RemnawaveV3._inventory` gives a device without model and platform."""


class PanelConfigurationError(RuntimeError):
    """The installation is assembled wrong; nothing is queued (not a temporary failure)."""


def _not_configured() -> DomainError:
    return DomainError(
        "panel_not_configured",
        "Панель Remnawave не настроена. Укажите адрес и токен в настройках.",
        503,
    )


def _unverified() -> DomainError:
    return DomainError(
        "panel_unavailable", "Панель ответила неожиданно. Попробуйте позже.", 503, retryable=True
    )


class PanelConnection:
    """HTTP client of one panel; requests and checks are the ones of `RemnawaveV3`."""

    _request = RemnawaveTest._request
    _inventory = RemnawaveV3._inventory

    def __init__(self, url: str, token: str, transport: httpx.BaseTransport | None = None):
        self.client = httpx.Client(
            base_url=url.rstrip("/") + "/api/",
            headers={"Authorization": "Bearer " + token},
            transport=transport,
            timeout=10,
            follow_redirects=False,
            trust_env=False,
        )

    def close(self) -> None:
        self.client.close()

    def devices(self, user_id: int) -> list[dict[str, Any]]:
        """Devices of a panel user, checked like the legacy inventory; none for a missing user."""
        try:
            return self._inventory({"user_id": str(user_id)})
        except PanelMissing:
            return []

    def delete_device(self, user_id: int, hwid: str) -> bool:
        """Deletes the device and checks it is gone; False when the panel did not list it."""
        if not any(item["hwid"] == hwid for item in self.devices(user_id)):
            return False
        self._request("POST", "hwid/devices/delete", {"userId": user_id, "hwid": hwid})
        if any(item["hwid"] == hwid for item in self.devices(user_id)):
            raise PanelUnavailable("panel_device_not_observed")
        return True


def _device(item: dict[str, Any]) -> Device:
    name, platform = item.get("name"), item.get("platform")
    return Device(
        hwid=item["hwid"],
        platform=platform,
        model=name if name not in (None, platform, UNKNOWN_DEVICE) else None,
        created_at=instant(item["created_at"]) if item.get("created_at") else None,
    )


def queued_sync(session: Session, sub: Subscription) -> bool:
    """Whether a sync of the subscription's current version is still waiting to run."""
    return bool(
        session.scalar(
            select(Job.id)
            .where(
                Job.kind.in_(SYNC_KINDS),
                Job.state.in_(LIVE_STATES),
                Job.payload["subscription_id"].as_string() == sub.id,
                Job.payload["version"].as_integer() == sub.version,
            )
            .limit(1)
        )
    )


def request_sync_in(session: Session, commerce: Any, subscription_id: str) -> bool:
    """Queues a sync in the caller's transaction; False when one is already queued.

    The checks and the lock order are those of the owner's «Синхронизировать»
    (`Admin.subscription_operation`): the owner account, then the subscription; no sync for a
    subscription in cleanup or archive, none in maintenance, none without confirmed rights.
    For a module that changes a subscription and wants the sync in the same transaction.
    """
    from sunrise_infrastructure import panel_entitlements
    from sunrise_infrastructure.retention import assert_mutation_allowed_in

    hint = session.get(Subscription, subscription_id)
    if hint is None:
        raise NotFound("Подписка не найдена.")
    owner = hint.account_id
    locked = commerce._lock_accounts_in(session, [owner])
    sub = session.scalar(
        select(Subscription)
        .where(Subscription.id == subscription_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if sub is None or sub.account_id != locked[owner]:
        raise NotFound("Подписка не найдена.")
    assert_mutation_allowed_in(session, sub)
    commerce._assert_new_operations(session)
    if not sub.expires_at or not sub.product_id:
        raise DomainError("rights_unverified", "Сначала подтвердите права подписки.", 409)
    if queued_sync(session, sub):
        return False
    prior_status = panel_entitlements.local_status(session, sub)
    sub.version += 1
    sub.status = "provisioning_pending"
    payload = commerce._provision_payload(session, sub, prior_status=prior_status, origin="owner")
    session.add(
        Job(
            key=f"sync:{sub.id}:{sub.version}",
            kind="provision",
            account_id=sub.account_id,
            payload=payload,
        )
    )
    session.flush()
    return True


@dataclass(frozen=True)
class _Target:
    """Where a subscription lives in the panel: its numeric user id, if it has one yet."""

    user_id: int | None


class StandalonePanel:
    """`PanelBackend` of the installation."""

    def __init__(self, ctx: StandaloneContext):
        self.ctx = ctx

    def __repr__(self) -> str:
        return "<StandalonePanel>"

    # Port

    async def request_sync(self, s: ShopScope, subscription_id: str) -> None:
        """Queues a sync of the subscription with the panel; a repeat while queued is a no-op."""
        check_scope(self.ctx, s)
        with temporary_errors():
            await self.ctx.run(self._request_sync, subscription_id)

    async def devices(self, s: ShopScope, subscription: CoreSubscription) -> list[Device]:
        """Devices from the panel; none for a subscription without a device limit (spec 5.6)."""
        check_scope(self.ctx, s)
        target = await self._target(subscription)
        if subscription.device_limit == 0 or target.user_id is None:
            return []
        connection = await self._connection()
        items = await self._panel(connection.devices, target.user_id)
        return [_device(item) for item in items]

    async def remove_device(self, s: ShopScope, subscription: CoreSubscription, hwid: str) -> None:
        """Deletes the device in the panel; a device the panel does not list changes nothing."""
        check_scope(self.ctx, s)
        target = await self._target(subscription)
        if target.user_id is None:
            return
        connection = await self._connection()
        await self._panel(connection.delete_device, target.user_id, hwid)

    # Internals, shared with row 2.5

    def commerce(self) -> Any:
        """The installation's `Commerce` for provisioning payloads (`ctx.extra["store.commerce"]`).

        It must be the live one, whose payloads carry the `scope_id` the production worker
        runs, or an explicit `local_test` one. Anything else is a configuration error: a
        payload the worker skips would supersede the real job and paid access would never
        reach the panel.
        """
        commerce = self.ctx.extra.get(COMMERCE_KEY)
        if commerce is None:
            raise PanelConfigurationError(
                f'standalone panel needs the installation Commerce in ctx.extra["{COMMERCE_KEY}"]'
            )
        if (
            not getattr(commerce, "live", False)
            and getattr(commerce, "local_test", False) is not True
        ):
            raise PanelConfigurationError(
                f'ctx.extra["{COMMERCE_KEY}"] is neither live nor local_test: its provisioning '
                "payloads would be skipped by the production worker"
            )
        return commerce

    def _request_sync(self, subscription_id: str) -> None:
        with self.ctx.transaction() as session:
            request_sync_in(session, self.commerce(), subscription_id)

    async def _target(self, subscription: CoreSubscription) -> _Target:
        def read() -> _Target:
            with self.ctx.transaction() as session:
                sub = session.get(Subscription, subscription.id)
                if sub is None:
                    raise NotFound("Подписка не найдена.")
                return _Target(sub.panel_user_id)

        with temporary_errors():
            return await self.ctx.run(read)

    async def _connection(self) -> PanelConnection:
        """The panel client for the current address and token; rebuilt when they change."""
        install, _ = await self.ctx.port("settings").install()
        url, token = install.panel.url, install.panel.token
        if not url or token is None or not token.get_secret_value():
            raise _not_configured()
        secret = token.get_secret_value()
        signature = (url, hashlib.sha256(secret.encode()).hexdigest(), id(self.ctx.panel_transport))
        cached = self.ctx.extra.get(CLIENT_KEY)
        if cached is not None and cached[0] == signature:
            return cached[1]
        connection = PanelConnection(url, secret, self.ctx.panel_transport)
        self.ctx.extra[CLIENT_KEY] = (signature, connection)
        if cached is not None:
            cached[1].close()
        return connection

    async def _panel(self, call: Any, *args: Any) -> Any:
        """Runs a blocking panel call; outages are temporary, odd answers a domain error."""
        try:
            return await self.ctx.run(call, *args)
        except PanelUnavailable as error:
            raise TemporaryFailure("panel unavailable") from error
        except (PanelReview, ValueError) as error:
            raise _unverified() from error


def make(ctx: StandaloneContext) -> StandalonePanel:
    return StandalonePanel(ctx)
