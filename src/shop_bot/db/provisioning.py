"""Durable provisioning operations and atomic fulfillment commit."""

import json

from shop_bot.core.exceptions import ServiceError
from shop_bot.core.money import minor_units, rub
from shop_bot.db.session import connect


def get_operation(order_id):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM provisioning_operations WHERE payment_id=?", (order_id,)
        ).fetchone()
        return dict(row) if row else None


def save_financials(order_id, financials):
    with connect() as conn:
        conn.execute(
            "UPDATE provisioning_operations SET financials=? WHERE payment_id=? AND financials='{}'",
            (json.dumps(financials), order_id),
        )


def bind_operation(order_id, remote_id):
    with connect(immediate=True) as conn:
        row = conn.execute(
            "SELECT remote_id FROM provisioning_operations WHERE payment_id=?", (order_id,)
        ).fetchone()
        if row[0] is not None and row[0] != remote_id:
            raise ServiceError("Идентификатор Remnawave изменился.")
        conn.execute(
            "UPDATE provisioning_operations SET remote_id=? WHERE payment_id=?",
            (remote_id, order_id),
        )


def insert_operation(order_id, key_id, username, expiry, plan, financials):
    with connect(immediate=True) as conn:
        if (
            key_id
            and conn.execute(
                "SELECT 1 FROM provisioning_operations WHERE subscription_id=? AND completed=0 AND payment_id!=?",
                (key_id, order_id),
            ).fetchone()
        ):
            raise ServiceError("Предыдущее продление ещё обрабатывается.")
        revision = (
            conn.execute(
                "SELECT access_revision FROM subscriptions WHERE id=?", (key_id,)
            ).fetchone()[0]
            if key_id
            else 0
        )
        conn.execute(
            "INSERT INTO provisioning_operations(payment_id,subscription_id,remote_username,target_expiry,plan_snapshot,financials,access_revision) VALUES (?,?,?,?,?,?,?)",
            (
                order_id,
                key_id,
                username,
                expiry,
                json.dumps(plan, default=str),
                json.dumps(financials),
                revision,
            ),
        )
    return get_operation(order_id)


def complete_fulfillment(order, operation, remote, plan, months, reward, referrer, notifications):
    with connect(immediate=True) as conn:
        payment = conn.execute(
            "SELECT status,review_required FROM payments WHERE id=?", (order["id"],)
        ).fetchone()
        status = payment["status"]
        persisted = conn.execute(
            "SELECT * FROM provisioning_operations WHERE payment_id=?", (order["id"],)
        ).fetchone()
        if status == "fulfilled":
            return persisted["subscription_id"]
        if (
            payment["review_required"]
            or status not in ("paid", "failed", "provisioning")
            or persisted["completed"]
        ):
            raise ServiceError("Недопустимое состояние платежа.")
        operation = dict(persisted)
        if operation["remote_id"] != remote.id:
            raise ServiceError("Идентификатор Remnawave изменился.")
        key_id = operation["subscription_id"]
        values = (
            remote.id,
            remote.username,
            str(remote.subscription_url),
            remote.expire_at.isoformat(),
            remote.status,
            remote.short_uuid,
        )
        if key_id:
            conn.execute(
                "UPDATE subscriptions SET remnawave_user_id=?,remote_username=?,subscription_url=?,expiry_date=?,status=?,short_uuid=?,plan_id=?,desired_status=CASE WHEN access_revision=? THEN NULL ELSE desired_status END,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (*values, plan.get("plan_id"), operation["access_revision"], key_id),
            )
        else:
            key_id = conn.execute(
                "INSERT INTO subscriptions(remnawave_user_id,remote_username,subscription_url,expiry_date,status,short_uuid,local_user_id,plan_id,service_name) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    *values,
                    order["local_user_id"],
                    plan.get("plan_id"),
                    plan.get("service_name", "VPN"),
                ),
            ).lastrowid
        conn.execute(
            "UPDATE provisioning_operations SET subscription_id=?,completed=1 WHERE payment_id=?",
            (key_id, order["id"]),
        )
        conn.execute(
            "UPDATE payments SET status='fulfilled',error=NULL,updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (order["id"],),
        )
        if order["provider"] == "trial":
            conn.execute("UPDATE users SET trial_used=1 WHERE id=?", (order["local_user_id"],))
        else:
            price = rub(order["amount_minor"])
            user = conn.execute(
                "SELECT total_spent_minor FROM users WHERE id=?", (order["local_user_id"],)
            ).fetchone()
            total = user[0] + order["amount_minor"]
            conn.execute(
                "UPDATE users SET total_spent_minor=?,total_spent=?,total_months=total_months+? WHERE id=?",
                (total, str(rub(total)), months, order["local_user_id"]),
            )
            if referrer and reward > 0:
                ref = conn.execute(
                    "SELECT referral_balance_minor,referral_balance_all_minor FROM users WHERE telegram_id=?",
                    (referrer,),
                ).fetchone()
                if ref:
                    balance, lifetime = ref[0] + minor_units(reward), ref[1] + minor_units(reward)
                    conn.execute(
                        "UPDATE users SET referral_balance_minor=?,referral_balance_all_minor=?,referral_balance=?,referral_balance_all=? WHERE telegram_id=?",
                        (balance, lifetime, str(rub(balance)), str(rub(lifetime)), referrer),
                    )
            tx_meta = json.dumps(
                dict(plan_name=plan["plan_name"], service_name=plan.get("service_name", "VPN"))
            )
            conn.execute(
                "INSERT INTO transactions(payment_id,user_id,username,status,amount_rub,payment_method,metadata,amount_rub_minor) VALUES (?,?,?,'fulfilled',?,?,?,?)",
                (
                    order["id"],
                    order["telegram_id"],
                    order["username"],
                    str(price),
                    order["provider"],
                    tx_meta,
                    order["amount_minor"],
                ),
            )
        for dedupe, recipient, payload in notifications:
            payload = dict(payload, key_id=key_id)
            conn.execute(
                "INSERT OR IGNORE INTO notifications(dedupe_key,telegram_id,payload) VALUES (?,?,?)",
                (dedupe, recipient, json.dumps(payload)),
            )

        return key_id
