"""Prepare durable provisioning snapshots and assemble the atomic fulfillment commit."""

import json
from datetime import timedelta
from decimal import Decimal

from shop_bot.core.exceptions import ServiceError
from shop_bot.core.time import parse_date, utcnow
from shop_bot.db import provisioning, repositories
from shop_bot.db.settings import get_setting
from shop_bot.db.subscriptions import get_key_by_id


def prepare(order, remote_expiry=None):
    if operation := provisioning.get_operation(order["id"]):
        if not json.loads(operation["financials"]):
            provisioning.save_financials(order["id"], snapshot_financials(order))
            operation = provisioning.get_operation(order["id"])
        return operation
    metadata = json.loads(order["metadata"])
    plan = metadata["plan"]
    key = None
    expiry = utcnow()
    if metadata["action"] == "extend":
        key = get_key_by_id(metadata["key_id"])
        if (
            not key
            or key["local_user_id"] != order["local_user_id"]
            or not key["remnawave_user_id"]
        ):
            raise ServiceError("Ключ требует переноса. Обратитесь в поддержку.")
        expiry = max(expiry, parse_date(key["expiry_date"]), remote_expiry or expiry)
    expiry += timedelta(days=metadata.get("trial_days", plan["months"] * 30))
    name = key["remote_username"] if key else "shop_" + order["id"].replace("-", "")[:30]
    financials = snapshot_financials(order)
    return provisioning.insert_operation(
        order["id"], key["key_id"] if key else None, name, expiry.isoformat(), plan, financials
    )


def snapshot_financials(order):
    price = Decimal(order["amount_minor"]) / 100
    user = repositories.get_user(order["telegram_id"])
    referrer = user["referred_by"] if get_setting("enable_referrals") == "true" else None
    reward = (
        (price * Decimal(get_setting("referral_percentage") or "0") / 100).quantize(Decimal(".01"))
        if referrer
        else Decimal(0)
    )
    percentage = Decimal(get_setting("referral_percentage") or "0")
    if not percentage.is_finite() or not 0 <= percentage <= 100:
        raise ValueError("Invalid referral percentage")
    admins = (get_setting("admin_telegram_id") or "").split(",")
    if any(value.strip() and not 0 < int(value.strip()) < 2**63 for value in admins):
        raise ValueError("Invalid admin ID")
    return dict(
        referrer=referrer,
        reward=str(reward),
        admins=list(dict.fromkeys(str(int(value.strip())) for value in admins if value.strip())),
    )


def finish(order, operation, remote):
    metadata = json.loads(order["metadata"])
    plan = json.loads(operation["plan_snapshot"])
    price = Decimal(order["amount_minor"]) / 100
    financials = json.loads(operation["financials"])
    referrer, reward = financials["referrer"], Decimal(financials["reward"])
    notices = [
        (
            "payment:" + order["id"],
            order["telegram_id"],
            dict(action=metadata["action"], payment_id=order["id"]),
        )
    ]
    if order["provider"] != "trial":
        for admin in financials["admins"]:
            if admin.strip().isdigit():
                notices.append(
                    (
                        f"admin:{order['id']}:{admin.strip()}",
                        int(admin),
                        dict(
                            kind="admin_purchase",
                            action=metadata["action"],
                            username=order["username"],
                            user_id=order["telegram_id"],
                            plan_name=plan["plan_name"],
                            amount=str(price),
                            provider=order["provider"],
                        ),
                    )
                )
        if referrer and reward > 0:
            notices.append(
                (
                    "referral:" + order["id"],
                    referrer,
                    dict(
                        kind="referral_reward",
                        username=order["username"],
                        amount=str(price),
                        reward=str(reward),
                    ),
                )
            )
    return provisioning.complete_fulfillment(
        order, operation, remote, plan, plan["months"], reward, referrer, notices
    )
