"""Standalone `PanelBackend` over the installation's Remnawave panel (plan 3.3 row 2.4).

- `request_sync` queues a legacy `provision` job of `v5_jobs`, the one `Provisioning.run_jobs`
  applies with the absolute `expireAt` and the read-back check (`panel_v3.py`). It does what the
  owner's «Синхронизировать» does (`Admin`, `subscription_operation`): the subscription version
  goes up and the job carries `Commerce._provision_payload` for that version, which supersedes
  older queued jobs. While a job for the current version is still queued, a repeat changes
  nothing, so the call can be repeated (plan 7.2).
- `devices` calls the panel directly, like hosted does (spec 5.6): `GET hwid/devices/{userId}`
  through the request and inventory checks of `RemnawaveV3`. Only a subscription with a device
  limit has devices to show.
- `remove_devices` goes the way the running bot went (row 3.3): with the installation's panel
  provider, the engine's `CustomerOperations.revoke_devices` queues `device_revoke` jobs, and the
  worker records the unlink for moderation (`DeviceModeration.complete`: `v9_device_unlinks`,
  the owner's notice «Удалено устройство», the counters behind `unlink_blocked`). Without a
  panel provider (an installation that cannot provision, and tests) it deletes directly with
  `POST hwid/devices/delete`. The owner's ban (`v5_accounts.unlink_blocked`) refuses both, and
  so does a panel that cannot be read when the unlink is confirmed (nothing is queued).

Panel address and token come from `install.panel` of the settings port (row 2.1); the HTTP
transport is `ctx.panel_transport`. The provisioning payload needs the installation's live
`Commerce`, shared as `ctx.extra["store.commerce"]` (row 2.2); without it `request_sync` raises
`PanelConfigurationError`.

Row 2.5, panel names by spec 5.4 (plan 10.6):

- The bot ID lives in the install settings (`install.telegram.bot_code`, the `v5_settings` row
  `site:install.telegram.bot_code`). Migration shop_0027 generates it on install and on upgrade;
  it never changes. `bot_code_in` reads it.
- A new panel user gets its name from the core rule (`vless_shopbot_core.panel_names`): the
  customer's base is computed once and kept in `v5_accounts.rw_name_base`, the name is reserved
  in `v5_subscriptions.rw_username`; the user gets the tag `<BID↑>`, `telegramId`, `email` and
  the description «бот @<username>». Provisioning asks for it through
  `Commerce.panel_naming` -> `new_user_naming_in`.
- Old names (`shop__…`) stay until the owner runs «Переименовать пользователей панели»:
  `PanelRename` previews the list (dry run), queues one `rw_user_rename` job per subscription
  and moves each one to a new panel user with the same link and keys (spec 5.6
  `rw.user.rename`). Every step is stored on the subscription before the next one, so a crash
  resumes where it stopped; errors go to `/operations`. Nothing starts until the owner confirms
  the live check of spec 11.4 item 37 (`PANEL_RENAME_LIVE_CHECKED=true`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError, OperationalError

from vless_shopbot_core.errors import Conflict, DomainError, Forbidden, NotFound, TemporaryFailure
from vless_shopbot_core.models import Device, DeviceRemoval, ShopScope
from vless_shopbot_core.models import Subscription as CoreSubscription
from vless_shopbot_core.operations import OperationRecord
from vless_shopbot_core.panel_names import (
    BOT_CODE_RE,
    MailSignup,
    PanelNameCollision,
    Signup,
    TelegramSignup,
    panel_name_base,
    panel_username,
)
from vless_shopbot_infrastructure.db import (
    Account,
    Audit,
    Job,
    PanelObservation,
    Setting,
    Subscription,
)
from vless_shopbot_infrastructure.db import Device as DeviceRow
from vless_shopbot_infrastructure.panel import (
    PanelMissing,
    PanelReview,
    PanelUnavailable,
    PanelUsernameConflict,
    RemnawaveTest,
)
from vless_shopbot_infrastructure.panel_v3 import RemnawaveV3, instant, production_binding_key
from vless_shopbot_infrastructure.retention import fenced_in

from .context import StandaloneContext, SystemClock
from .jobs import backoff, check_scope, close_operation, put_operation, temporary_errors

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

__all__ = [
    "BOT_CODE_KEY",
    "RENAME_ENV",
    "RENAME_KIND",
    "PanelConfigurationError",
    "PanelConnection",
    "PanelRename",
    "RenamePreview",
    "StandalonePanel",
    "bot_code_in",
    "follows_rule",
    "make",
    "new_user_naming_in",
    "queued_sync",
    "rename_service",
    "request_sync_in",
    "reserve_name_in",
]

log = logging.getLogger(__name__)

COMMERCE_KEY = "store.commerce"
"""`ctx.extra` key of the installation's `Commerce`, shared by the store module (row 2.2)."""
CLIENT_KEY = "panel.client"
SYNC_KINDS = ("provision", "credential_rotate")
"""Legacy jobs that bring a subscription in line with the panel."""
LIVE_STATES = ("pending", "in_flight")
UNKNOWN_DEVICE = "Устройство"
HELD = "Удаление VPN-подписки требует проверки. Изменения этой подписки временно недоступны."
"""The refusal of an unlink of a held subscription (row 3.8); the core refuses it first."""
UNLINK_BLOCKED = "Отвязка устройств ограничена владельцем. Обратитесь в поддержку."
PANEL_REVIEW = "Данные панели требуют проверки. Отвязка не отправлена."
"""`Conflict` panel_review_required of an unlink; the core shows `devices_unlink_review`."""
"""The refusal of `DeviceModeration.assert_unlink_allowed`, word for word."""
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

    # Calls of `rw.user.rename` (row 2.5, spec 5.6)

    def user(self, user_id: int) -> dict[str, Any] | None:
        """`GET users/{id}`; None when the panel has no such user."""
        return _checked_user(self._request("GET", f"users/{int(user_id)}", missing=True))

    def user_by_name(self, username: str) -> dict[str, Any] | None:
        return _checked_user(self._request("GET", "users/by-username/" + username, missing=True))

    def revoke(self, user_id: int) -> None:
        """New `shortUuid`, `vlessUuid` and passwords for the user (spec 5.6, step 2)."""
        self._request("POST", f"users/{int(user_id)}/actions/revoke", {})

    def create_user(self, body: dict[str, Any]) -> dict[str, Any]:
        """`POST users`. Only an explicit 4xx is a refusal (`PanelRejected`); an answer that
        does not read right may mean the user was made, so it is `PanelReview`."""
        try:
            response = self.client.post("users", json=body)
        except httpx.HTTPError:
            raise PanelUnavailable("panel_unavailable") from None
        status = response.status_code
        if status >= 500 or status == 429:
            raise PanelUnavailable("panel_unavailable")
        if 400 <= status < 500:
            try:
                error = response.json()
            except ValueError:
                error = None
            if (
                isinstance(error, dict)
                and error.get("errorCode") == "A019"
                and error.get("message") == "User username already exists"
            ):
                raise PanelUsernameConflict("panel_username_conflict")
            raise PanelRejected("panel_rejected_user")
        if status not in (200, 201) or len(response.content) > 65536:
            raise PanelReview("panel_response_unverified")
        try:
            envelope = response.json()
        except ValueError:
            raise PanelReview("panel_response_unverified") from None
        user = _checked_user(envelope.get("response") if isinstance(envelope, dict) else None)
        if user is None:
            raise PanelReview("panel_response_unverified")
        return user

    def delete_user(self, user_id: int) -> None:
        """`DELETE users/{id}`; a user already gone counts as deleted (spec 5.7)."""
        self._request("DELETE", f"users/{int(user_id)}", missing=True)

    def raw_devices(self, user_id: int) -> list[dict[str, Any]]:
        """HWID devices with the fields `POST hwid/devices` takes, checked like the inventory."""
        result = self._request("GET", f"hwid/devices/{int(user_id)}", missing=True) or {}
        devices = result.get("devices", [])
        if not isinstance(devices, list) or len(devices) > 100:
            raise PanelReview("panel_response_unverified")
        found, seen = [], set()
        for item in devices:
            hwid = item.get("hwid") if isinstance(item, dict) else None
            if (
                not isinstance(hwid, str)
                or not 1 <= len(hwid) <= 512
                or any(ord(c) <= 32 for c in hwid)
                or hwid in seen
                or item.get("userId") != int(user_id)
            ):
                raise PanelReview("panel_device_denied")
            seen.add(hwid)
            device = {"hwid": hwid}
            for key, limit in DEVICE_FIELDS.items():
                value = item.get(key)
                if isinstance(value, str) and value:
                    device[key] = value[:limit]
            found.append(device)
        return found

    def add_device(self, user_id: int, device: dict[str, Any]) -> None:
        """`POST hwid/devices` for the user (spec 5.6, step 4)."""
        self._request("POST", "hwid/devices", {**device, "userId": int(user_id)})


class PanelRejected(PanelReview):
    """The panel answered a request with an explicit 4xx: nothing was made."""


DEVICE_FIELDS = {"platform": 100, "osVersion": 100, "deviceModel": 200, "userAgent": 500}
"""Optional fields of an HWID device carried to the new user, with length limits."""


def _checked_user(user: Any) -> dict[str, Any] | None:
    """A panel user with the fields the rename relies on, or None for a missing one."""
    if user is None:
        return None
    if (
        not isinstance(user, dict)
        or type(user.get("id")) is not int
        or not 1 <= user["id"] <= 9007199254740991
        or not isinstance(user.get("username"), str)
        or not isinstance(user.get("shortUuid"), str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{16,64}", user["shortUuid"])
    ):
        raise PanelReview("panel_response_unverified")
    return user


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
    from vless_shopbot_infrastructure import panel_entitlements
    from vless_shopbot_infrastructure.retention import assert_mutation_allowed_in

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
    """Where a subscription lives in the panel: its numeric user id, if it has one yet, and
    whether the engine holds it for deletion or has deleted it (row 3.8)."""

    user_id: int | None
    held: bool = False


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
        if target.held or subscription.device_limit == 0 or target.user_id is None:
            return []  # nothing is read from the panel for a held subscription (row 3.8)
        connection = await self._connection()
        items = await self._panel(connection.devices, target.user_id)
        return [_device(item) for item in items]

    async def remove_devices(
        self,
        s: ShopScope,
        subscription: CoreSubscription,
        hwids: list[str],
        bulk: bool,
        request_key: str,
    ) -> DeviceRemoval:
        """The engine's moderated revoke with a panel provider, else a direct delete (row 3.3).

        A panel that cannot be read first gets nothing (as the old bot): `TemporaryFailure`
        when it is down, `Conflict` panel_review_required when its data needs checking. A
        failure once a delete may have gone out is the outcome "review" (ports.py).
        """
        check_scope(self.ctx, s)
        target = await self._target(subscription)
        if target.held:
            raise Conflict(HELD, "subscription_held")
        account_id = await self.ctx.run(self._unlink_allowed, subscription.id)
        if target.user_id is None:
            return "done"
        if getattr(self.commerce(), "panel_provider", None) is not None:
            return await self._panel(
                self._revoke, account_id, subscription.id, hwids, bulk, request_key
            )
        connection = await self._connection()
        await self._readable(connection.devices, target.user_id)
        for hwid in hwids:
            try:
                await self.ctx.run(connection.delete_device, target.user_id, hwid)
            except (PanelUnavailable, PanelReview, ValueError) as error:
                log.warning(
                    "operation=device_delete result=review error_type=%s", type(error).__name__
                )
                return "review"
        return "done"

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

    def _unlink_allowed(self, subscription_id: str) -> int:
        """The owner of the subscription, unless the owner of the shop banned their unlinks."""
        with self.ctx.transaction() as session:
            sub = session.get(Subscription, subscription_id)
            if sub is None:
                raise NotFound("Подписка не найдена.")
            account = session.get(Account, sub.account_id)
            if account is not None and account.unlink_blocked:
                raise Forbidden(UNLINK_BLOCKED, "device_unlink_blocked")
            return sub.account_id

    def _revoke(
        self, account_id: int, subscription_id: str, hwids: list[str], bulk: bool, key: str
    ) -> DeviceRemoval:
        """`revoke_devices` as the old devices screen called it, after its panel refresh."""
        from vless_shopbot_infrastructure.customer_operations import CustomerOperations

        commerce = self.commerce()
        # The old screen refreshed the inventory first: `v5_devices` follow the panel. A panel
        # that cannot be read now gets no unlink chosen from the stored list.
        refreshed = commerce._refresh_panel(account_id, subscription_id)
        failed = {r.get("error") for r in refreshed.values() if r.get("status") == "error"}
        if "panel_unavailable" in failed:
            raise TemporaryFailure("panel unavailable")
        if failed:
            raise Conflict(PANEL_REVIEW, "panel_review_required")
        with self.ctx.transaction() as session:
            rows = session.scalars(
                select(DeviceRow).where(
                    DeviceRow.subscription_id == subscription_id, DeviceRow.panel_hwid.in_(hwids)
                )
            ).all()
            # Revoked rows stay in the selection, so a repeat sends the same request.
            selection = {row.id: row.generation for row in rows}
        if not selection:
            return "done"
        digest = hashlib.sha256(key.encode()).hexdigest()[:40]
        try:
            result = CustomerOperations(commerce).revoke_devices(
                account_id,
                subscription_id,
                sorted(selection),
                "tg-unlink:" + digest,
                confirmed=True,
                expected_generations=selection,
                operation_mode="bulk" if bulk else "single",
            )
        except DomainError as error:
            if error.code == "device_unlink_blocked":
                raise Forbidden(error.message, error.code) from None
            raise
        status = result.get("status")
        return (
            "done"
            if status == "revoked"
            else "review"
            if status == "review_required"
            else "pending"
        )

    def _request_sync(self, subscription_id: str) -> None:
        with self.ctx.transaction() as session:
            request_sync_in(session, self.commerce(), subscription_id)

    async def _target(self, subscription: CoreSubscription) -> _Target:
        def read() -> _Target:
            with self.ctx.transaction() as session:
                sub = session.get(Subscription, subscription.id)
                if sub is None:
                    raise NotFound("Подписка не найдена.")
                return _Target(sub.panel_user_id, fenced_in(session, sub, include_legacy=False))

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

    async def _readable(self, call: Any, *args: Any) -> Any:
        """A panel read before an unlink: down is temporary, odd data a review (row 3.8)."""
        try:
            return await self.ctx.run(call, *args)
        except PanelUnavailable as error:
            raise TemporaryFailure("panel unavailable") from error
        except (PanelReview, ValueError) as error:
            raise Conflict(PANEL_REVIEW, "panel_review_required") from error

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


# --- Row 2.5: bot ID and panel names (spec 3.3, 5.4) ----------------------------------------------

BOT_CODE_KEY = "site:install.telegram.bot_code"
"""The `v5_settings` row of `install.telegram.bot_code` (settings map of row 2.1)."""
BOT_CODE_ALPHABET = "bcdfghjklmnpqrstvwxz0123456789"
_BOT_USERNAME = re.compile(r"[A-Za-z0-9_]{4,32}")


def new_bot_code() -> str:
    """A random bot ID by spec 3.3: 6 characters of lowercase consonants without y and digits."""
    return "".join(secrets.choice(BOT_CODE_ALPHABET) for _ in range(6))


def _stored_code(value: Any) -> str | None:
    if not isinstance(value, Mapping) or not isinstance(value.get("value"), str):
        return None
    try:
        code = json.loads(value["value"])
    except ValueError:
        return None
    return code if isinstance(code, str) and BOT_CODE_RE.fullmatch(code) else None


def bot_code_in(session: Session) -> str:
    """The installation's bot ID; once stored it never changes (spec 3.3, plan 10.6).

    Migration shop_0027 stores it on install and on upgrade. A row removed by hand is restored
    from the names already given (the ID starts every name), or generated when there are none.
    An unreadable stored value is a configuration error, not a reason to pick another ID.
    """
    row = session.get(Setting, BOT_CODE_KEY)
    if row is not None:
        code = _stored_code(row.value)
        if code is None:
            raise PanelConfigurationError("stored bot ID is not valid: install.telegram.bot_code")
        return code
    used = session.scalar(
        select(Subscription.rw_username).where(Subscription.rw_username.is_not(None)).limit(1)
    )
    code = used[:6] if used and BOT_CODE_RE.fullmatch(used[:6]) else new_bot_code()
    session.execute(
        insert(Setting)
        .values(key=BOT_CODE_KEY, value={"value": json.dumps(code)})
        .on_conflict_do_nothing(index_elements=[Setting.key])
    )
    row = session.get(Setting, BOT_CODE_KEY, populate_existing=True)
    stored = _stored_code(row.value) if row is not None else None
    if stored is None:
        raise PanelConfigurationError("bot ID could not be stored")
    return stored


def follows_rule(name: Any, bot_code: str) -> bool:
    """Whether a panel username is a spec 5.4 name of this bot; any other name is old (10.6)."""
    return (
        isinstance(name, str)
        and len(name) <= 36
        and re.fullmatch(
            re.escape(bot_code) + r"_(?:tg_[0-9]{1,16}|mail_[a-z0-9_]{1,25})(?:-[1-9][0-9]{0,2})?",
            name,
        )
        is not None
    )


def panel_description(bot_username: str | None) -> str:
    """Description of a panel user in standalone (spec 5.4): «бот @<username>»."""
    name = (bot_username or "").strip().lstrip("@")
    return f"бот @{name}" if _BOT_USERNAME.fullmatch(name) else "бот"


def _signup(account: Account) -> Signup | None:
    """How the customer is known: Telegram first, then email; None without either."""
    if account.telegram_id is not None:
        return TelegramSignup(int(account.telegram_id))
    if account.email:
        return MailSignup(account.email)
    return None


def _taken(
    session: Session, account_id: int, planned: frozenset[str] | set[str] = frozenset()
) -> Callable[[str], bool]:
    def taken(base: str) -> bool:
        if base in planned:
            return True
        return (
            session.scalar(
                select(Account.id)
                .where(Account.rw_name_base == base, Account.id != account_id)
                .limit(1)
            )
            is not None
        )

    return taken


def _free_name(session: Session, base: str, subscription_id: str, seq: int = 1) -> str:
    """The name of the base with the subscription's number `seq` (spec 5.4, item 2):
    `<base>` for #1, `<base>-<seq>` for the others.

    The counter (shop_0028) never gives a number twice, so the name is free; a name another
    subscription already holds (one named before the counter existed) moves to the next number.
    """
    taken = set(
        session.scalars(
            select(Subscription.rw_username).where(
                Subscription.id != subscription_id,
                (Subscription.rw_username == base)
                | Subscription.rw_username.startswith(base + "-", autoescape=True),
            )
        )
    )
    while panel_username(base, seq) in taken:
        seq += 1
    return panel_username(base, seq)


def reserve_name_in(session: Session, account: Account, sub: Subscription) -> str | None:
    """Reserves the subscription's panel name by spec 5.4 in the caller's transaction.

    The customer's base is computed once (`rw_name_base`), the name goes to `rw_username`; both
    are unique, so a concurrent transaction that took the same value makes this one compute
    again (spec 5.4, item 3). None when the customer has neither Telegram nor email. The caller
    holds the account and the subscription locked.
    """
    if sub.rw_username:
        return sub.rw_username
    signup = _signup(account)
    if signup is None:
        return None
    code = bot_code_in(session)
    for _ in range(3):
        try:
            with session.begin_nested():
                if not account.rw_name_base:
                    account.rw_name_base = panel_name_base(
                        code, signup, _taken(session, account.id)
                    )
                    session.flush()
                sub.rw_username = _free_name(session, account.rw_name_base, sub.id, sub.seq)
                session.flush()
            return sub.rw_username
        except IntegrityError:
            continue
    raise TemporaryFailure("panel name reservation kept colliding")


def new_user_naming_in(
    session: Session, account: Account, sub: Subscription, bot_username: str | None
) -> dict[str, Any] | None:
    """What provisioning needs for a new panel user by spec 5.4, or None for the legacy name.

    `username` is reserved on the subscription; `naming` goes to the binding record (version 2:
    the name is fixed); `extras` are the tag `<BID↑>` and the description, sent with
    `telegramId` and `email` when the user is created.
    """
    try:
        username = reserve_name_in(session, account, sub)
    except PanelNameCollision:
        # Spec 5.4: all email candidates taken; the job stops for the owner.
        raise PanelReview("panel_name_collision") from None
    if username is None:
        return None
    code = bot_code_in(session)
    return {
        "username": username,
        "naming": {
            "version": 2,
            "bot_code": code,
            "base": account.rw_name_base,
            "username": username,
        },
        "extras": {"tag": code.upper(), "description": panel_description(bot_username)},
    }


# --- Row 2.5: «Переименовать пользователей панели» (spec 5.6 `rw.user.rename`) --------------------

RENAME_KIND = "rw_user_rename"
"""`v5_jobs` kind of one subscription's move; states as in `jobs.py`, never `pending`."""
RENAME_ENV = "PANEL_RENAME_LIVE_CHECKED"
"""Set to `true` once the owner passed the live check of spec 11.4 item 37 on a test panel."""
SCHEDULED, RUNNING, DONE, FAILED = "scheduled", "running", "done", "failed"
RENAME_LEASE = timedelta(minutes=10)
"""A claimed job not finished within this time is claimed again (a crashed worker)."""
BUSY_RETRY = timedelta(minutes=1)
HOLDING_RETRY = timedelta(minutes=1)
"""Retry delay of a move between the snapshot and the new user, whatever the attempt."""
RENAME_GIVE_UP = 12
"""Attempts that met an unavailable panel before the job fails into `/operations`."""
PREVIEW_LIMIT = 50
PANEL_STEPS = ("saved", "revoked", "created")
HOLDING_STEPS = ("saved", "revoked")
"""Steps where provisioning waits and the client's link may be released: never terminal."""
"""Steps after the panel user was read: the move has to be finished or rolled back."""
SYNC_JOB_KINDS = ("provision", "credential_rotate", "device_revoke")
LIVE_CHECK = (
    "Перед запуском проверьте перенос на тестовой панели: после «revoke» старого пользователя "
    "панель принимает его прежние shortUuid и vlessUuid для нового, перенесённые устройства "
    "учитываются в лимите, приложения работают без повторного добавления ссылки. Затем задайте "
    f"{RENAME_ENV}=true в .env и перезапустите бота."
)
STEP_LABELS = {
    None: "ещё не начат",
    "planned": "новое имя выбрано",
    "saved": "данные сохранены",
    "revoked": "ссылка освобождена",
    "created": "новый пользователь создан",
    "done": "перенесён",
    "failed": "не перенесён",
    "skipped": "нет в панели",
}
LINK_CHANGED_HINT = (
    "Панель не приняла перенос. Пользователь остался со старым именем, но ссылка подписки "
    "сменилась: попросите его обновить подписку в приложении."
)
HINTS = {
    "panel_rejected_user": LINK_CHANGED_HINT,
    "panel_rejected_revoke": LINK_CHANGED_HINT,
    "panel_link_not_kept": LINK_CHANGED_HINT,
    "panel_keys_not_kept": LINK_CHANGED_HINT,
    "panel_revoke_kept_uuid": LINK_CHANGED_HINT,
    "panel_username_taken": (
        "Новое имя занято чужим пользователем панели. Ничего не менялось, ссылка прежняя. "
        "Проверьте пользователя с этим именем в панели и запустите переименование снова."
    ),
    "panel_username_foreign": (
        "Новое имя занято чужим пользователем панели. Пользователь остался со старым именем, "
        "ссылка подписки сменилась: попросите его обновить подписку. Проверьте пользователя "
        "с этим именем в панели."
    ),
    "panel_rejected_device": (
        "Пользователь перенесён, ссылка работает. Не все устройства перенеслись или старый "
        "пользователь не удалён. Запустите переименование ещё раз."
    ),
    "panel_rejected_delete": (
        "Пользователь перенесён, ссылка работает. Старый пользователь не удалён. Запустите "
        "переименование ещё раз или удалите его в панели."
    ),
    "panel_unavailable": (
        "Панель долго не отвечала. Запустите переименование ещё раз, когда она заработает."
    ),
}
STUCK_HINT = (
    "Перенос пользователя застрял между шагами, ссылка клиента может не работать. Бот "
    "повторяет попытки сам. Проверьте, что панель доступна и токен действует."
)
DEFAULT_HINT = (
    "Переименование этого пользователя остановлено, ссылка и доступ не менялись. Проверьте "
    "пользователя в панели и запустите переименование ещё раз."
)


class _Later(Exception):
    """The subscription is busy; try again soon without counting an attempt."""


class _Stop(Exception):
    """The move stops here for the owner; what was done stays recorded on the subscription."""


class _Reject(Exception):
    """The panel refused the move after the link could have been released: roll back."""

    def __init__(self, code: str, created_id: int | None = None):
        super().__init__(code)
        self.created_id = created_id


@dataclass(frozen=True)
class RenameItem:
    """One panel user with an old name and the name it would get."""

    subscription_id: str
    old_name: str
    new_name: str | None
    """None when the customer has neither Telegram nor email: the move would stop."""
    step: str | None


@dataclass(frozen=True)
class RenamePreview:
    """The dry run the owner sees before starting (and the plan digest the form sends back)."""

    bot_code: str
    enabled: bool
    total: int
    items: tuple[RenameItem, ...]
    plan: str
    jobs: Mapping[str, int] = field(default_factory=dict)


def _error_code(error: BaseException) -> str:
    if isinstance(error, _Reject | _Stop | PanelReview) and str(error):
        return str(error)
    if isinstance(error, PanelReview):
        return "panel_review_required"
    log.error("operation=panel_rename error_type=%s", type(error).__name__)
    return type(error).__name__


def rename_record_id(subscription_id: str) -> str:
    return "rw-rename:" + subscription_id[:50]


def _now_iso(moment: datetime) -> str:
    return moment.isoformat()


class PanelRename:
    """Moves panel users with old names to spec 5.4 names, one background job per subscription.

    Each step is committed on the subscription (`rw_rename_step` and the `rw_old_*` fields)
    before the next panel call, so a repeat continues where the last run stopped. The steps:
    `planned` (new name reserved), `saved` (old user, keys and devices read), `revoked` (the old
    user got new keys, the link is free), `created` (new user with the old link and keys, the
    subscription points to it), `done` (devices moved, old user deleted). A subscription is
    worked on under the same advisory lock as `Provisioning`, and provisioning jobs wait while
    a move is between `saved` and `created`.
    """

    def __init__(self, ctx: StandaloneContext):
        self.ctx = ctx

    def __repr__(self) -> str:
        return "<PanelRename>"

    @property
    def enabled(self) -> bool:
        return (self.ctx.env.get(RENAME_ENV) or "").strip().lower() == "true"

    # Dry run and start

    def _bindings(self, session: Session) -> dict[str, dict[str, Any]]:
        rows = session.scalars(select(Setting).where(Setting.key.startswith("panel_production:")))
        found = {}
        for row in rows:
            value = row.value if isinstance(row.value, dict) else {}
            binding = value.get("binding")
            if isinstance(binding, dict) and isinstance(value.get("subscription_id"), str):
                found[value["subscription_id"]] = binding
        return found

    def _plan_in(self, session: Session) -> tuple[str, list[RenameItem], str]:
        """Bot ID, every panel user with an old name, and the digest of that list."""
        code = bot_code_in(session)
        bindings = self._bindings(session)
        rows = session.execute(
            select(Subscription, Account)
            .join(Account, Account.id == Subscription.account_id)
            .where(Subscription.panel_user_id.is_not(None))
            .order_by(Subscription.id)
        ).all()
        items, planned = [], set()
        for sub, account in rows:
            binding = bindings.get(sub.id)
            if binding is None or binding.get("user_id") != str(sub.panel_user_id):
                continue  # not a user this installation created; nothing to move
            if follows_rule(binding.get("username"), code):
                continue
            items.append(
                RenameItem(
                    sub.id,
                    str(binding.get("username")),
                    self._planned_name(session, sub, account, code, planned),
                    sub.rw_rename_step,
                )
            )
        plan = hashlib.sha256(
            "|".join([code, *(f"{i.subscription_id}:{i.old_name}" for i in items)]).encode()
        ).hexdigest()[:32]
        return code, items, plan

    @staticmethod
    def _planned_name(
        session: Session, sub: Subscription, account: Account, code: str, planned: set[str]
    ) -> str | None:
        if sub.rw_username:
            return sub.rw_username
        signup = _signup(account)
        if signup is None:
            return None
        base = account.rw_name_base
        if not base:
            try:
                base = panel_name_base(code, signup, _taken(session, account.id, planned))
            except PanelNameCollision:
                return None
            planned.add(base)
        return _free_name(session, base, sub.id, sub.seq)

    def preview(self) -> RenamePreview:
        """What a start would do now; changes nothing."""
        with temporary_errors(), self.ctx.transaction() as session:
            code, items, plan = self._plan_in(session)
            jobs = {
                state: count
                for state, count in session.execute(
                    text("SELECT state, count(*) FROM v5_jobs WHERE kind = :kind GROUP BY state"),
                    {"kind": RENAME_KIND},
                )
            }
        return RenamePreview(
            bot_code=code,
            enabled=self.enabled,
            total=len(items),
            items=tuple(items[:PREVIEW_LIMIT]),
            plan=plan,
            jobs=jobs,
        )

    def start(self, plan: str, confirmed: bool, actor: str) -> int:
        """Queues a move for every listed user, and again for moves that stopped before.

        Refused unless the live check is confirmed in env, the owner ticked the confirmation
        and `plan` is the digest of the list as it is now (the owner saw this dry run).
        """
        if not self.enabled:
            raise DomainError("panel_rename_unconfirmed", LIVE_CHECK, 409)
        if not confirmed:
            raise DomainError(
                "panel_rename_unconfirmed",
                "Отметьте, что проверили список и предупредили пользователей о коротком перерыве.",
                400,
            )
        moment = self.ctx.clock.now()
        with temporary_errors(), self.ctx.transaction() as session:
            _, items, current = self._plan_in(session)
            if plan != current:
                raise DomainError(
                    "panel_rename_stale",
                    "Список изменился. Проверьте его ещё раз и запустите снова.",
                    409,
                )
            stuck = session.scalars(
                select(Subscription.id).where(Subscription.rw_rename_step.in_(PANEL_STEPS))
            )
            queued = 0
            for sid in dict.fromkeys([*(item.subscription_id for item in items), *stuck]):
                queued += self._queue_in(session, sid, moment, actor)
            session.add(
                Audit(
                    actor_id=int(actor) if actor.isdigit() else None,
                    action="panel_rename_started",
                    target="panel",
                    reason=f"Поставлено в очередь: {queued}",
                    details={"actor": actor, "plan": plan, "queued": queued},
                    created_at=moment,
                )
            )
        return queued

    def _queue_in(self, session: Session, sid: str, moment: datetime, actor: str) -> int:
        sub = session.scalar(select(Subscription).where(Subscription.id == sid).with_for_update())
        if sub is None:
            return 0
        if sub.rw_rename_step in ("failed", "skipped", "done"):
            _clear_transfer(sub)  # a new run starts over; the old user is still the one in use
            sub.rw_rename_step, sub.rw_rename = None, None
        key = "rw-rename:" + sid
        row = session.scalar(select(Job).where(Job.key == key).with_for_update())
        if row is None:
            session.add(
                Job(
                    key=key,
                    kind=RENAME_KIND,
                    account_id=sub.account_id,
                    payload={"subscription_id": sid, "requested_by": actor},
                    state=SCHEDULED,
                    attempts=0,
                    available_at=moment,
                )
            )
            session.flush()
            return 1
        if row.state in (DONE, FAILED):
            row.state, row.attempts, row.last_error, row.available_at = SCHEDULED, 0, None, moment
            row.payload = {"subscription_id": sid, "requested_by": actor}
            return 1
        return 0

    # Worker

    def run_due(self, limit: int = 10) -> int:
        """Runs due moves; returns how many finished. Called by the worker loop.

        Without the env confirmation only moves already past the panel read are continued:
        a half-done move is never left behind.
        """
        with temporary_errors():
            claims = self._claim(limit)
        done = 0
        for job_id, sid, attempts in claims:
            state, error, delay = self._process(sid)
            with temporary_errors():
                self._finish(job_id, sid, attempts, state, error, delay)
            done += state == DONE
        return done

    def _claim(self, limit: int) -> list[tuple[str, str, int]]:
        moment = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            query = (
                select(Job)
                .join(Subscription, Subscription.id == Job.payload["subscription_id"].as_string())
                .where(
                    Job.kind == RENAME_KIND,
                    Job.state.in_([SCHEDULED, RUNNING]),
                    Job.available_at <= moment,
                )
                .order_by(Job.available_at, Job.id)
                .limit(max(1, min(limit, 100)))
                .with_for_update(of=Job, skip_locked=True)
            )
            if not self.enabled:
                query = query.where(Subscription.rw_rename_step.in_(PANEL_STEPS))
            claims = []
            for row in session.scalars(query):
                row.state, row.attempts = RUNNING, row.attempts + 1
                row.available_at = moment + RENAME_LEASE
                claims.append((row.id, row.payload["subscription_id"], row.attempts))
            return claims

    def _finish(
        self,
        job_id: str,
        sid: str,
        attempts: int,
        state: str,
        error: str | None,
        delay: timedelta | None,
    ) -> None:
        moment = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            row = session.scalar(select(Job).where(Job.id == job_id).with_for_update())
            if row is None or row.state != RUNNING or row.attempts != attempts:
                return  # the lease ran out and another worker owns the job now
            sub = session.get(Subscription, sid)
            holding = sub is not None and sub.rw_rename_step in HOLDING_STEPS
            if error == "subscription_busy":
                row.attempts -= 1
            elif state == SCHEDULED and holding:
                # Past the snapshot the client may have no VPN: retry soon, never give up, and
                # alert at once (writing the same record again changes nothing).
                put_operation(session, self._stuck(session, sid, row, moment, error))
                delay = HOLDING_RETRY
            elif state == SCHEDULED and row.attempts >= RENAME_GIVE_UP:
                state = FAILED
            row.state, row.last_error = state, error
            if state == SCHEDULED:
                row.available_at = moment + (delay or backoff(row.attempts))
            elif state == FAILED:
                put_operation(session, self._failure(session, sid, row, moment), reopen=True)
            else:
                close_operation(session, "job", rename_record_id(sid))

    def _stuck(
        self, session: Session, sid: str, row: Job, moment: datetime, error: str | None
    ) -> OperationRecord:
        record = self._failure(session, sid, row, moment)
        details = tuple(
            (label, error or "") if label == "Ошибка" else (label, value)
            for label, value in record.details
        )
        return replace(record, state="pending", details=details, hint=STUCK_HINT)

    def _failure(self, session: Session, sid: str, row: Job, moment: datetime) -> OperationRecord:
        sub = session.get(Subscription, sid)
        notes = (sub.rw_rename or {}) if sub is not None else {}
        error = row.last_error or ""
        return OperationRecord(
            kind="job",
            id=rename_record_id(sid),
            state="failed",
            created_at=moment,
            details=(
                ("Задача", "переименование пользователя панели"),
                ("Подписка", sid),
                (
                    "Старое имя",
                    str(sub.rw_old_username or notes.get("old_username", ""))
                    if sub is not None
                    else "",
                ),
                ("Новое имя", str(notes.get("new_username", ""))),
                ("Шаг", STEP_LABELS.get(sub.rw_rename_step if sub else None, "")),
                ("Ошибка", error),
            ),
            hint=HINTS.get(error, DEFAULT_HINT),
            can_resolve=True,
        )

    def _process(self, sid: str) -> tuple[str, str | None, timedelta | None]:
        """One subscription under its advisory lock: (job state, error code, delay)."""
        key = {"key": "sunrise:panel:" + sid}
        with self.ctx.db.engine.connect() as lock:
            acquired = lock.scalar(
                text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))"), key
            )
            lock.commit()
            if not acquired:
                return SCHEDULED, "subscription_busy", BUSY_RETRY
            try:
                return self._rename(sid)
            finally:
                lock.execute(text("SELECT pg_advisory_unlock(hashtextextended(:key, 0))"), key)
                lock.commit()

    def _rename(self, sid: str) -> tuple[str, str | None, timedelta | None]:
        connection: PanelConnection | None = None
        try:
            connection = self._connection()
            for _ in range(8):
                state = self._read(sid)
                notes = state["rw_rename"] or {}
                step = state["rw_rename_step"]
                if notes.get("rejected"):
                    self._roll_back(connection, sid)
                elif step in (None, "planned"):
                    self._save(connection, sid)
                elif step == "saved":
                    self._revoke(connection, sid, state)
                elif step == "revoked":
                    self._create(connection, sid, state)
                elif step == "created":
                    self._move(connection, sid, state)
                elif step in ("done", "skipped"):
                    return DONE, None, None
                else:
                    return FAILED, notes.get("error") or "rename_failed", None
            raise RuntimeError("rename did not settle")
        except _Later as later:
            return SCHEDULED, str(later), BUSY_RETRY
        except (PanelUnavailable, TemporaryFailure, OperationalError):
            return SCHEDULED, "panel_unavailable", None
        except Exception as error:  # _Reject, _Stop, PanelReview, anything else
            code = _error_code(error)
            if not isinstance(error, _Reject) and not self._holding(sid):
                return FAILED, code, None
            # Past the snapshot a definitive error rolls back: the client keeps a working link.
            return self._reject(connection, sid, code, getattr(error, "created_id", None))
        finally:
            if connection is not None:
                connection.close()

    def _holding(self, sid: str) -> bool:
        """Whether the move is between the snapshot and the new user; unknown counts as yes."""
        try:
            return self._read(sid)["rw_rename_step"] in HOLDING_STEPS
        except Exception:
            return True

    def _reject(
        self, connection: PanelConnection | None, sid: str, code: str, created_id: int | None
    ) -> tuple[str, str | None, timedelta | None]:
        """Rolls back; a rollback that cannot finish now is retried, never left half-done."""
        try:
            self._mark_rejected(sid, code, created_id)
            self._roll_back(connection, sid)
        except (PanelUnavailable, TemporaryFailure, OperationalError):
            return SCHEDULED, "panel_unavailable", None
        except Exception as error:
            return SCHEDULED, "rollback_" + _error_code(error), None
        return FAILED, code, None

    def _connection(self) -> PanelConnection:
        from .settings import stored_install_settings

        install = stored_install_settings(self.ctx)
        url, token = install.panel.url, install.panel.token
        if not url or token is None or not token.get_secret_value():
            raise _Stop("panel_not_configured")
        return PanelConnection(url, token.get_secret_value(), self.ctx.panel_transport)

    # State on the subscription

    def _read(self, sid: str) -> dict[str, Any]:
        with self.ctx.transaction() as session:
            sub = session.get(Subscription, sid, populate_existing=True)
            if sub is None:
                raise _Stop("subscription_missing")
            return {
                name: getattr(sub, name)
                for name in (
                    "account_id",
                    "panel_user_id",
                    "rw_username",
                    "rw_rename_step",
                    "rw_old_user_id",
                    "rw_old_username",
                    "rw_old_short_uuid",
                    "rw_old_vless_uuid",
                    "rw_old_trojan_password",
                    "rw_old_ss_password",
                    "rw_old_devices",
                    "rw_rename",
                )
            }

    @staticmethod
    def _locked(session: Session, sid: str) -> tuple[Subscription, Account, Setting]:
        """Account, then subscription, then binding record: the lock order of provisioning."""
        hint = session.get(Subscription, sid)
        if hint is None:
            raise _Stop("subscription_missing")
        account = session.scalar(
            select(Account)
            .where(Account.id == hint.account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        sub = session.scalar(
            select(Subscription)
            .where(Subscription.id == sid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        record = session.scalar(
            select(Setting).where(Setting.key == production_binding_key(sid)).with_for_update()
        )
        binding = record.value.get("binding") if record and isinstance(record.value, dict) else None
        if sub is None or account is None or sub.account_id != account.id:
            raise _Later("subscription_busy")
        if not isinstance(binding, dict) or binding.get("user_id") is None:
            raise _Stop("panel_binding_missing")
        return sub, account, record

    # Steps

    def _save(self, connection: PanelConnection, sid: str) -> None:
        """Step 1: reserve the new name, read the old user, its keys and devices, store them."""
        moment = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            sub, account, record = self._locked(session, sid)
            binding = dict(record.value["binding"])
            if sub.rw_rename_step is None:
                code = bot_code_in(session)
                if binding["user_id"] != str(sub.panel_user_id):
                    raise _Stop("panel_binding_mismatch")
                if follows_rule(binding.get("username"), code):
                    sub.rw_rename_step = "done"  # already named by the rule
                    return
                busy = session.scalar(
                    select(Job.id)
                    .where(
                        Job.kind.in_(SYNC_JOB_KINDS),
                        Job.state.in_(LIVE_STATES),
                        Job.payload["subscription_id"].as_string() == sid,
                    )
                    .limit(1)
                )
                if busy:
                    raise _Later("subscription_busy")  # let provisioning finish first
                try:
                    name = reserve_name_in(session, account, sub)
                except PanelNameCollision:
                    raise _Stop("panel_name_collision") from None
                if name is None:
                    raise _Stop("contact_required")
                sub.rw_rename_step = "planned"
                sub.rw_rename = {
                    "old_username": binding["username"],
                    "new_username": name,
                    "planned_at": _now_iso(moment),
                }
            new_name = sub.rw_username
        old_id = int(binding["user_id"])
        user = connection.user(old_id)
        if user is None:
            with self.ctx.transaction() as session:
                sub, _, _ = self._locked(session, sid)
                if sub.rw_rename_step == "planned":
                    sub.rw_rename_step, sub.rw_username = "skipped", None
            return
        if user["username"] != binding["username"] or user["shortUuid"] != binding["short_uuid"]:
            raise _Stop("panel_identity_mismatch")
        keys = {name: user.get(name) for name in ("vlessUuid", "trojanPassword", "ssPassword")}
        if not all(isinstance(value, str) and 1 <= len(value) <= 200 for value in keys.values()):
            raise PanelReview("panel_response_unverified")
        squads = user.get("activeInternalSquads")
        if not isinstance(squads, list) or not all(
            isinstance(item, dict) and isinstance(item.get("uuid"), str) for item in squads
        ):
            raise PanelReview("panel_response_unverified")
        holder = connection.user_by_name(new_name) if new_name else None
        if holder is not None and holder["id"] != old_id:
            # Spec 5.4 item 4: a user we do not know has the name; stop before any change.
            raise _Stop("panel_username_taken")
        devices = connection.raw_devices(old_id)
        snapshot = {
            "expireAt": user.get("expireAt"),
            "status": user.get("status"),
            "hwidDeviceLimit": user.get("hwidDeviceLimit"),
            "trafficLimitBytes": user.get("trafficLimitBytes"),
            "trafficLimitStrategy": user.get("trafficLimitStrategy"),
            "activeInternalSquads": [item["uuid"] for item in squads],
            "externalSquadUuid": user.get("externalSquadUuid"),
        }
        with self.ctx.transaction() as session:
            sub, _, record = self._locked(session, sid)
            if sub.rw_rename_step != "planned" or record.value["binding"] != binding:
                raise _Later("rename_changed")
            sub.rw_old_user_id, sub.rw_old_username = old_id, binding["username"]
            sub.rw_old_short_uuid = user["shortUuid"]
            sub.rw_old_vless_uuid = keys["vlessUuid"]
            sub.rw_old_trojan_password = keys["trojanPassword"]
            sub.rw_old_ss_password = keys["ssPassword"]
            sub.rw_old_devices = devices
            sub.rw_rename = (sub.rw_rename or {}) | {"snapshot": snapshot}
            sub.rw_rename_step = "saved"

    def _revoke(self, connection: PanelConnection, sid: str, state: dict[str, Any]) -> None:
        """Step 2: the old user gets new keys, so its link and keys are free (spec 5.6)."""
        old_id, old_short = state["rw_old_user_id"], state["rw_old_short_uuid"]
        user = connection.user(old_id)
        if user is not None:
            if user["username"] != state["rw_old_username"]:
                raise _Stop("panel_identity_mismatch")
            if user["shortUuid"] == old_short:
                try:
                    connection.revoke(old_id)
                except PanelReview:
                    raise _Reject("panel_rejected_revoke") from None
                user = connection.user(old_id)
                if user is not None and user["shortUuid"] == old_short:
                    raise PanelUnavailable("panel_revoke_not_observed")
            if user is not None and user.get("vlessUuid") == state["rw_old_vless_uuid"]:
                raise _Reject("panel_revoke_kept_uuid")
        self._step(sid, "saved", "revoked")

    def _create(self, connection: PanelConnection, sid: str, state: dict[str, Any]) -> None:
        """Step 3: a new user with the new name and the old link and keys; the subscription
        and every stored copy of its binding point to it."""
        from vless_shopbot_infrastructure.panel_contacts import profile_contacts

        name, notes = state["rw_username"], state["rw_rename"] or {}
        snapshot = notes.get("snapshot") or {}
        with self.ctx.transaction() as session:
            code = bot_code_in(session)
            account = session.get(Account, state["account_id"])
            contacts = profile_contacts(account)
        bot = self._bot_username()
        body: dict[str, Any] = {
            "username": name,
            "shortUuid": state["rw_old_short_uuid"],
            "vlessUuid": state["rw_old_vless_uuid"],
            "trojanPassword": state["rw_old_trojan_password"],
            "ssPassword": state["rw_old_ss_password"],
            "expireAt": snapshot.get("expireAt"),
            "status": "DISABLED" if snapshot.get("status") == "DISABLED" else "ACTIVE",
            "activeInternalSquads": snapshot.get("activeInternalSquads") or [],
            "tag": code.upper(),
            "description": panel_description(bot),
        }
        for key in (
            "hwidDeviceLimit",
            "trafficLimitBytes",
            "trafficLimitStrategy",
            "externalSquadUuid",
        ):
            if snapshot.get(key) is not None:
                body[key] = snapshot[key]
        body.update({key: value for key, value in contacts.items() if value is not None})
        old_short = state["rw_old_short_uuid"]
        created_id = notes.get("created_id")
        user = connection.user_by_name(name)
        if user is None:
            try:
                user = connection.create_user(body)
            except PanelRejected:
                raise _Reject("panel_rejected_user") from None
            except PanelUsernameConflict:
                # The name appeared since the check: ours only if it holds the old link.
                user = connection.user_by_name(name)
                if user is None:
                    raise PanelUnavailable("panel_username_not_observed") from None
                if user["shortUuid"] != old_short:
                    raise _Reject("panel_username_foreign") from None
            except (PanelReview, PanelUnavailable):
                # The panel may have made the user and lost the answer: look it up.
                user = connection.user_by_name(name)
                if user is None:
                    raise PanelUnavailable("panel_creation_unresolved") from None
            created_id = user["id"]
            self._note(sid, created_id=created_id)  # before any check: a retry knows it
        elif created_id is not None and user["id"] != created_id:
            raise _Reject("panel_username_foreign")  # ours is gone, someone else has the name
        elif created_id is None:
            if user["shortUuid"] != old_short:
                raise _Reject("panel_username_foreign")  # spec 5.4 item 4: not ours
            created_id = user["id"]  # made by an attempt that crashed before noting it
            self._note(sid, created_id=created_id)
        if user["shortUuid"] != old_short or user["username"] != name:
            raise _Reject("panel_link_not_kept", created_id)
        if "vlessUuid" in user and user["vlessUuid"] != state["rw_old_vless_uuid"]:
            raise _Reject("panel_keys_not_kept", created_id)
        new_id, url = user["id"], user.get("subscriptionUrl")
        with self.ctx.transaction() as session:
            sub, _, record = self._locked(session, sid)
            if sub.rw_rename_step != "revoked":
                raise _Later("rename_changed")
            if session.scalar(
                select(Subscription.id).where(
                    Subscription.panel_user_id == new_id, Subscription.id != sid
                )
            ):
                raise _Stop("panel_identity_collision")
            previous = dict(record.value["binding"])
            current = previous | {"username": name, "user_id": str(new_id)}
            _rebase_in(session, sid, previous, current, sub.rw_old_user_id, new_id)
            value = record.value | {"binding": current}
            if isinstance(url, str) and url.startswith("https://"):
                value["connection_url"] = url
                sub.connection_url = url
            record.value = value
            sub.panel_user_id = new_id
            sub.rw_rename = (sub.rw_rename or {}) | {"new_user_id": new_id}
            sub.rw_rename_step = "created"

    def _move(self, connection: PanelConnection, sid: str, state: dict[str, Any]) -> None:
        """Steps 4–5: devices to the new user, then the old user is deleted."""
        new_id = state["panel_user_id"]
        devices = state["rw_old_devices"] or []
        present = {item["hwid"] for item in connection.raw_devices(new_id)}
        for device in devices:
            if device["hwid"] not in present:
                try:
                    connection.add_device(new_id, device)
                except PanelReview:
                    raise _Stop("panel_rejected_device") from None
        present = {item["hwid"] for item in connection.raw_devices(new_id)}
        if any(device["hwid"] not in present for device in devices):
            raise PanelUnavailable("panel_device_not_observed")
        if state["rw_old_user_id"] and state["rw_old_user_id"] != new_id:
            try:
                connection.delete_user(state["rw_old_user_id"])
            except PanelReview:
                raise _Stop("panel_rejected_delete") from None
        moment = self.ctx.clock.now()
        with self.ctx.transaction() as session:
            sub, _, _ = self._locked(session, sid)
            if sub.rw_rename_step != "created":
                raise _Later("rename_changed")
            _clear_transfer(sub)
            sub.rw_rename = (sub.rw_rename or {}) | {"finished_at": _now_iso(moment)}
            sub.rw_rename_step = "done"

    def _step(self, sid: str, expected: str, step: str) -> None:
        with self.ctx.transaction() as session:
            sub, _, _ = self._locked(session, sid)
            if sub.rw_rename_step != expected:
                raise _Later("rename_changed")
            sub.rw_rename_step = step

    def _mark_rejected(self, sid: str, code: str, created_id: int | None) -> None:
        with self.ctx.transaction() as session:
            sub = session.scalar(
                select(Subscription).where(Subscription.id == sid).with_for_update()
            )
            if sub is not None:
                notes = sub.rw_rename or {}
                sub.rw_rename = notes | {
                    "rejected": notes.get("rejected") or code,
                    "created_id": created_id or notes.get("created_id"),
                }

    def _note(self, sid: str, **values: Any) -> None:
        with self.ctx.transaction() as session:
            sub = session.scalar(
                select(Subscription).where(Subscription.id == sid).with_for_update()
            )
            if sub is not None:
                sub.rw_rename = (sub.rw_rename or {}) | values

    def _roll_back(self, connection: PanelConnection | None, sid: str) -> None:
        """After a refusal: remove a new user we made, keep the old user and take its new link.

        The old user was revoked, so its link changed; the subscription follows it the way
        «Сбросить ссылку» would. The reserved new name is released.
        """
        if connection is None:
            raise PanelUnavailable("panel_unavailable")
        state = self._read(sid)
        notes = state["rw_rename"] or {}
        if notes.get("created_id"):
            connection.delete_user(notes["created_id"])
        elif state["rw_username"] and state["rw_old_short_uuid"]:
            try:
                found = connection.user_by_name(state["rw_username"])
            except PanelReview:
                found = None  # best effort: the old user's link matters more
            if found is not None and found["shortUuid"] == state["rw_old_short_uuid"]:
                connection.delete_user(found["id"])  # ours, made before a lost answer
        old = connection.user(state["rw_old_user_id"]) if state["rw_old_user_id"] else None
        with self.ctx.transaction() as session:
            sub, _, record = self._locked(session, sid)
            previous = dict(record.value["binding"])
            if (
                old is not None
                and old["username"] == previous["username"]
                and old["shortUuid"] != previous["short_uuid"]
            ):
                current = previous | {"short_uuid": old["shortUuid"]}
                _rebase_in(session, sid, previous, current)
                value = record.value | {"binding": current}
                url = old.get("subscriptionUrl")
                if isinstance(url, str) and url.startswith("https://"):
                    value["connection_url"] = url
                    sub.connection_url = url
                record.value = value
                sub.short_uuid = old["shortUuid"]
            _clear_transfer(sub)
            sub.rw_username = None
            sub.rw_rename = {
                key: value for key, value in notes.items() if key not in ("rejected", "created_id")
            } | {"error": notes.get("rejected")}
            sub.rw_rename_step = "failed"

    def _bot_username(self) -> str | None:
        from shop_bot.port.configuration import Configuration

        return Configuration(self.ctx.db).get("telegram_bot_username")


def _clear_transfer(sub: Subscription) -> None:
    """Drops the saved keys and devices; the old user's id and name stay for the record."""
    sub.rw_old_short_uuid = sub.rw_old_vless_uuid = None
    sub.rw_old_trojan_password = sub.rw_old_ss_password = None
    sub.rw_old_devices = None


def _rebase_in(
    session: Session,
    sid: str,
    previous: dict[str, Any],
    current: dict[str, Any],
    old_user_id: int | None = None,
    new_user_id: int | None = None,
) -> None:
    """Every stored copy of the subscription's binding follows the new one.

    Entitlement markers, owner markers, observations and queued jobs compare their copy with
    the binding record; a copy left behind would put later work into review.
    """
    nonce = previous.get("origin_nonce")
    rows = session.scalars(
        select(Setting)
        .where(Setting.value["binding"]["origin_nonce"].as_string() == nonce)
        .with_for_update()
    )
    for row in rows:
        if isinstance(row.value, dict) and row.value.get("binding") == previous:
            row.value = row.value | {"binding": current}
    for item in session.scalars(
        select(PanelObservation).where(PanelObservation.subscription_id == sid).with_for_update()
    ):
        payload = item.payload if isinstance(item.payload, dict) else {}
        if payload.get("binding") == previous:
            item.payload = payload | {"binding": current}
        if (
            new_user_id is not None
            and item.kind == "user"
            and item.resource_id == str(old_user_id)
            and session.scalar(
                select(PanelObservation.id).where(
                    PanelObservation.kind == "user",
                    PanelObservation.resource_id == str(new_user_id),
                )
            )
            is None
        ):
            item.resource_id = str(new_user_id)
    for job in session.scalars(
        select(Job).where(Job.payload["subscription_id"].as_string() == sid).with_for_update()
    ):
        changed = {
            key: current
            for key in ("panel_binding", "binding", "applied_binding")
            if job.payload.get(key) == previous
        }
        if changed:
            job.payload = job.payload | changed
    session.flush()


def rename_service(
    db: Any,
    instance_id: str,
    *,
    env: Mapping[str, str] | None = None,
    clock: Any = None,
    transport: httpx.BaseTransport | None = None,
) -> PanelRename:
    """`PanelRename` for the web panel and the worker loop of the running installation."""
    with db.transaction() as session:
        code = bot_code_in(session)
    token = (env or os.environ).get("TELEGRAM_BOT_TOKEN", "")
    prefix = token.partition(":")[0]
    ctx = StandaloneContext(
        db=db,
        scope=ShopScope(
            shop_id=str(instance_id),
            bot_id="shop",
            bot_code=code,
            tg_bot_id=int(prefix) if prefix.isdigit() else 0,
        ),
        clock=clock or SystemClock(),
        env=env if env is not None else os.environ,
        panel_transport=transport,
    )
    return PanelRename(ctx)
