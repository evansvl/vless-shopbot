"""Explicit owner alerts for admitted infrastructure billing events."""

import hashlib
import json
from types import SimpleNamespace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from .db import Account, Alias, Notification, Setting, StaffRole
from .panel import PanelUnavailable
from .panel_event_routes import policy_in
from .staff_permissions import StaffPermissions

CRM_EVENT = "crm.infra_billing_node_payment_in_48hrs"


class InfraIntent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: StrictInt = Field(default=1, ge=1, le=1)
    owner_id: str = Field(pattern=r"^[1-9][0-9]{0,18}$")
    notification_id: str
    panel_origin: str
    environment: Literal["local_test", "sandbox", "live"]
    provider_name: str
    node_name: str
    next_billing_at: str


def owner_account_in(session, settings):
    """Select one explicit current canonical owner, never infer a grant through an alias."""
    from .staff_permissions import telegram_admin_ids

    if not telegram_admin_ids(settings):
        return None
    try:
        with session.begin_nested():
            permissions = StaffPermissions(SimpleNamespace(db=None, settings=settings))
            owners = []
            candidates = session.scalars(
                select(Account)
                .join(StaffRole, StaffRole.account_id == Account.id)
                .where(StaffRole.role == "owner")
                .order_by(Account.id)
                .with_for_update(of=Account, nowait=True)
                .execution_options(populate_existing=True)
            )
            for account in candidates:
                # Archive already owns the customer row. Never wait for a
                # different owner row that a sorted identity merge may hold.
                grant = session.get(
                    StaffRole, account.id, populate_existing=True, with_for_update={"nowait": True}
                )
                alias = session.get(Alias, account.id, populate_existing=True)
                if (
                    grant
                    and grant.role == "owner"
                    and alias is None
                    and permissions.role_in(session, account) == "owner"
                ):
                    owners.append(account)
            # Successful locks remain until the outer transaction commits,
            # including the Notification account FK check performed by flush.
            return owners[0] if len(owners) == 1 else None
    except OperationalError as error:
        if getattr(error.orig, "sqlstate", None) == "55P03":
            raise PanelUnavailable("owner_notice_busy") from None
        raise


def crm_intent_in(session, panel, settings, events, notifications):
    policy = policy_in(session, panel, settings)
    if policy is None:
        return {"status": "denied"}
    mapped = []
    for _, _, _, payload in events:
        route = next(
            (
                route
                for route in policy.infra
                if route.provider_name == payload["provider_name"] and route.node_name == payload["node_name"]
            ),
            None,
        )
        if route is None:
            return {"status": "denied"}
        mapped.append((route, payload))
    owner = owner_account_in(session, settings)
    if owner is None:
        return {"status": "error", "error": "owner_notice_unavailable"}
    for route, payload in mapped:
        key = (
            "infra_notice:"
            + hashlib.sha256(
                json.dumps(
                    [
                        policy.panel_origin,
                        policy.environment,
                        route.provider_name,
                        route.node_name,
                        payload["next_billing_at"],
                    ],
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
        )
        row = session.scalar(select(Setting).where(Setting.key == key).with_for_update())
        if row is not None:
            try:
                intent = InfraIntent.model_validate(row.value)
                alias = session.get(Alias, int(intent.owner_id))
                canonical = alias.canonical_id if alias else int(intent.owner_id)
                notice = session.get(Notification, intent.notification_id)
                if (
                    canonical != owner.id
                    or notice is None
                    or notice.account_id != owner.id
                    or notice.kind != "infra_billing_due"
                    or notice.audience != "owner"
                ):
                    raise ValueError
            except (ValidationError, ValueError):
                return {"status": "error", "error": "panel_review_required"}
            continue
        notice = notifications.emit_in(
            session,
            owner.id,
            key,
            "infra_billing_due",
            "Оплата сервера через 48 часов",
            f"Сервер: {route.safe_label}\nСрок оплаты UTC по событию панели: {payload['next_billing_at']}\nСумма и валюта: неизвестна. Автоматическая оплата не выполняется.",
            channel="auto",
            owner_only=True,
        )
        session.add(
            Setting(
                key=key,
                value=InfraIntent(
                    owner_id=str(owner.id),
                    notification_id=notice.id,
                    panel_origin=policy.panel_origin,
                    environment=policy.environment,
                    provider_name=route.provider_name,
                    node_name=route.node_name,
                    next_billing_at=payload["next_billing_at"],
                ).model_dump(),
            )
        )
    return {"status": "ok"}
