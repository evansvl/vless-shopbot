"""Atomic shared configuration; credentials stay private and environment overrides still win."""

import logging
from contextlib import contextmanager
from decimal import Decimal

from sqlalchemy import select

from vless_shopbot_infrastructure.db import Setting, active_transaction

log = logging.getLogger(__name__)


class Configuration:
    def __init__(self, database):
        self.db = database

    @contextmanager
    def session(self):
        current = active_transaction.get()
        if current and current[0] is self.db:
            yield current[1]
        else:
            with self.db.transaction() as session:
                yield session

    def all(self):
        with self.session() as session:
            values = {}
            for row in session.scalars(select(Setting).where(Setting.key.like("site:%"))):
                if isinstance(row.value, dict) and isinstance(row.value.get("value"), str):
                    values[row.key[5:]] = row.value["value"]
                else:
                    log.error(
                        "operation=configuration_read setting=%s error_type=MalformedSetting",
                        row.key,
                    )
            discounts = session.get(Setting, "discounts")
            if discounts and isinstance(discounts.value, dict):
                policy = discounts.value
                values.update(
                    referral_percentage=str(policy.get("referral_percent", "0")),
                    referral_discount=str(
                        (policy.get("referral_welcome") or {}).get("percent", "0")
                    ),
                    discount_cap=str(policy.get("cap", "100")),
                    bonus_cap=str(policy.get("bonus_cap", "100")),
                )
            legal = session.get(Setting, "legal")
            if legal and isinstance(legal.value, dict):
                for document in legal.value.get("documents", []):
                    if not isinstance(document, dict) or not all(
                        isinstance(document.get(key), str)
                        for key in ("document_type", "url", "version")
                    ):
                        continue
                    prefix = "terms" if document["document_type"] == "offer" else "privacy"
                    values[prefix + "_url"] = document["url"]
                    values[prefix + "_version"] = document["version"]
            maintenance = session.get(Setting, "maintenance")
            values["maintenance_enabled"] = (
                "true"
                if maintenance
                and isinstance(maintenance.value, dict)
                and maintenance.value.get("enabled")
                else "false"
            )
            return values

    def get(self, key):
        return self.all().get(key)

    def update(self, values):
        with self.session() as session:
            for key, value in values.items():
                row = session.get(Setting, "site:" + key)
                if row:
                    row.value = {"value": value}
                else:
                    session.add(Setting(key="site:" + key, value={"value": value}))
            session.flush()
            if set(values) & {
                "enable_referrals",
                "referral_percentage",
                "referral_discount",
                "discount_cap",
                "bonus_cap",
            }:
                row = session.scalar(
                    select(Setting).where(Setting.key == "discounts").with_for_update()
                )
                policy = dict(row.value)
                current = {
                    item.key[5:]: item.value["value"]
                    for item in session.scalars(select(Setting).where(Setting.key.like("site:%")))
                }
                enabled = current.get("enable_referrals") == "true"
                policy["referrals_enabled"] = enabled
                if set(values) & {"enable_referrals", "referral_percentage"}:
                    policy["referral_percent"] = current.get("referral_percentage", "0")
                if set(values) & {"enable_referrals", "referral_discount"}:
                    percent = current.get("referral_discount", "0")
                    policy["referral_welcome"] = {
                        "enabled": enabled and Decimal(percent) > 0,
                        "percent": percent,
                    }
                for key, target in (("discount_cap", "cap"), ("bonus_cap", "bonus_cap")):
                    if key in values:
                        policy[target] = values[key]
                row.value = policy
            if set(values) & {"terms_url", "terms_version", "privacy_url", "privacy_version"}:
                current = self.all()
                current.update(values)
                documents = [
                    {
                        "document_type": kind,
                        "version": current.get(prefix + "_version") or "1",
                        "url": current.get(prefix + "_url") or "",
                    }
                    for kind, prefix in (("offer", "terms"), ("privacy", "privacy"))
                ]
                row = session.get(Setting, "legal")
                if row:
                    row.value = {"documents": documents}
                else:
                    session.add(Setting(key="legal", value={"documents": documents}))
            if "maintenance_enabled" in values:
                row = session.get(Setting, "maintenance")
                value = {"enabled": values["maintenance_enabled"] == "true"}
                if row:
                    row.value = value
                else:
                    session.add(Setting(key="maintenance", value=value))
