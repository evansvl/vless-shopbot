"""Payment order and invoice persistence."""

import json
import time

from shop_bot.core.exceptions import ServiceError
from shop_bot.db.session import connect


def insert_order(
    order_id,
    user_id,
    provider,
    amount_minor,
    metadata,
    *,
    status="pending",
    checkout_key=None,
    provider_context=None,
):
    with connect() as conn:
        conn.execute(
            "INSERT INTO payments(id,local_user_id,provider,amount_minor,metadata,status,checkout_key,provider_context) VALUES (?,?,?,?,?,?,?,?)",
            (
                order_id,
                user_id,
                provider,
                amount_minor,
                json.dumps(metadata, default=str),
                status,
                checkout_key,
                provider_context,
            ),
        )


def get_order(order_id):
    with connect() as conn:
        row = conn.execute(
            "SELECT p.*,u.telegram_id,u.username FROM payments p JOIN users u ON u.id=p.local_user_id WHERE p.id=?",
            (order_id,),
        ).fetchone()
        if not row:
            raise ServiceError("Платёж не найден.")
        return dict(row)


def checkout_order(checkout_key, telegram_id):
    with connect() as conn:
        row = conn.execute(
            "SELECT p.id FROM payments p JOIN users u ON u.id=p.local_user_id WHERE checkout_key=? AND u.telegram_id=?",
            (checkout_key, telegram_id),
        ).fetchone()
    return get_order(row[0]) if row else None


def order_by_external_id(provider, external_id):
    with connect() as conn:
        row = conn.execute(
            "SELECT id FROM payments WHERE provider=? AND provider_id=?", (provider, external_id)
        ).fetchone()
        return row[0] if row else None


def attach_invoice(order_id, invoice):
    with connect(immediate=True) as conn:
        row = conn.execute(
            "SELECT metadata,provider_id FROM payments WHERE id=?", (order_id,)
        ).fetchone()
        if row["provider_id"] is not None and row["provider_id"] != str(invoice.id):
            raise ServiceError("Идентификатор платежа не совпадает.")
        conn.execute(
            "UPDATE payments SET provider_id=COALESCE(provider_id,?),invoice_url=? WHERE id=?",
            (str(invoice.id), invoice.url, order_id),
        )


def claim_invoice(order_id):
    with connect() as conn:
        return (
            conn.execute(
                "UPDATE payments SET status='invoice_creating',updated_at=CURRENT_TIMESTAMP,next_poll=? WHERE id=? AND status='pending' AND provider_id IS NULL AND review_required=0",
                (time.time() + 120, order_id),
            ).rowcount
            == 1
        )


def attach_provider(order_id, provider_id):
    with connect() as conn:
        conn.execute(
            "UPDATE payments SET provider_id=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='pending'",
            (str(provider_id), order_id),
        )


def confirm_payment(order_id, provider, provider_id, amount_minor, currency):
    from shop_bot.db.payment_events import apply
    from shop_bot.integrations.payments.common import PaymentEvent

    return apply(
        provider, PaymentEvent(str(provider_id or ""), order_id, amount_minor, currency, "paid")
    )


def set_payment_state(order_id, status, error=None):
    with connect() as conn:
        failed = status == "failed"
        if failed:
            row = conn.execute("SELECT attempts FROM payments WHERE id=?", (order_id,)).fetchone()
            attempts = row[0] if row else 0
            delay = min(3600, 30 * 2 ** min(attempts, 7))
            if attempts >= 19:
                status, error = "manual_review", "ProvisioningRetriesExhausted"
        else:
            delay = 0
        if status == "pending":
            condition = " AND status IN ('pending','invoice_creating','invoice_unknown') AND provider_id IS NOT NULL AND review_required=0"
        elif status in ("invoice_failed", "invoice_unknown"):
            condition = " AND status IN ('pending','invoice_creating')"
        else:
            condition = " AND status IN ('paid','failed','provisioning') AND review_required=0"
        result = conn.execute(
            "UPDATE payments SET status=?,error=?,updated_at=CURRENT_TIMESTAMP,attempts=attempts+?,next_attempt=? WHERE id=?"
            + condition,
            (
                status,
                error,
                int(failed),
                time.time() + delay if status == "failed" else 0,
                order_id,
            ),
        )
        return result.rowcount == 1


def recoverable_orders(providers):
    with connect() as conn:
        return [
            r[0]
            for r in conn.execute(
                "SELECT id FROM payments WHERE status IN ('paid','failed','provisioning') AND review_required=0 AND next_attempt<=? AND provider IN ("
                + ",".join("?" for _ in providers)
                + ") ORDER BY next_attempt,created_at,rowid LIMIT 50",
                (time.time(), *providers),
            )
        ]
