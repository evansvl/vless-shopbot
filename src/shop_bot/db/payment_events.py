"""Monotonic provider facts; refunds require review and never silently revoke access."""

import logging

from shop_bot.core.exceptions import ServiceError
from shop_bot.db.session import connect

log = logging.getLogger(__name__)
REVIEW = {"chargeback", "refunded", "refund_pending", "refund_failed", "manual_review"}
INCOMPLETE = (
    "pending",
    "invoice_failed",
    "invoice_creating",
    "invoice_unknown",
    "canceled",
    "expired",
    "payment_failed",
    "reconciliation_required",
)


def apply(provider, event, context=None):
    if not isinstance(event.external_id, str) or not event.external_id.strip():
        raise ServiceError("Неизвестный платёж.")
    with connect(immediate=True) as conn:
        row = conn.execute(
            "SELECT * FROM payments WHERE id=?"
            if event.order_id
            else "SELECT * FROM payments WHERE provider=? AND provider_id=?",
            (event.order_id,) if event.order_id else (provider, event.external_id),
        ).fetchone()
        if (
            not row
            or row["provider"] != provider
            or row["provider_id"] not in (None, event.external_id)
            or (context and row["provider_context"] not in (None, context))
        ):
            raise ServiceError("Неизвестный платёж.")
        if row["amount_minor"] != event.amount_minor or row["currency"] != event.currency:
            raise ServiceError("Сумма или валюта платежа не совпадает.")
        if conn.execute(
            "SELECT 1 FROM payments WHERE provider=? AND provider_id=? AND id!=?",
            (provider, event.external_id, row["id"]),
        ).fetchone():
            raise ServiceError("Платёж уже связан с другим заказом.")
        conn.execute(
            "UPDATE payments SET provider_id=COALESCE(provider_id,?) WHERE id=?",
            (event.external_id, row["id"]),
        )
        conn.execute(
            "INSERT OR IGNORE INTO payment_events(payment_id,status,external_id) VALUES (?,?,?)",
            (row["id"], event.status, event.external_id),
        )
        status, provider_status = row["status"], row["provider_status"]
        review = row["review_required"] or event.status in REVIEW
        if event.status in REVIEW:
            # Keep fulfilled as an accounting fact; operational review is orthogonal.
            if status != "fulfilled":
                status = "manual_review"
            if provider_status not in ("refunded", "chargeback"):
                provider_status = event.status
        elif not review:
            if event.status == "paid":
                if status in INCOMPLETE:
                    status = "paid"
                provider_status = "paid"
            elif provider_status != "paid" and status in INCOMPLETE:
                if event.status != "pending":
                    status = event.status
                    provider_status = event.status
                elif provider_status is None:
                    provider_status = "pending"
        conn.execute(
            "UPDATE payments SET status=?,provider_status=?,review_required=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (status, provider_status, int(review), row["id"]),
        )
    log.log(
        logging.WARNING if review else logging.INFO,
        "operation=payment_event provider=%s payment_id=%s external_id=%s status=%s review=%s",
        provider,
        row["id"],
        event.external_id,
        event.status,
        bool(review),
    )
    return row["id"]
