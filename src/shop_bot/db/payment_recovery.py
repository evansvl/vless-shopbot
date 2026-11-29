"""Durable bounded provider status checks, separate from fulfillment retries."""

import time

from shop_bot.db.session import connect

STATES = "'pending','invoice_creating','invoice_unknown'"
MAX_ATTEMPTS = 24


def ready(providers):
    with connect() as conn:
        return [
            row[0]
            for provider in providers
            for row in conn.execute(
                f"SELECT id FROM payments WHERE status IN ({STATES}) AND review_required=0 AND next_poll<=? AND (provider_id IS NOT NULL OR status!='pending') AND provider=? ORDER BY next_poll,rowid LIMIT 10",
                (time.time(), provider),
            )
        ]


def claim(order_id):
    with connect(immediate=True) as conn:
        row = conn.execute("SELECT * FROM payments WHERE id=?", (order_id,)).fetchone()
        if (
            row["status"] not in ("pending", "invoice_creating", "invoice_unknown")
            or row["review_required"]
            or row["next_poll"] > time.time()
        ):
            return False
        if row["poll_attempts"] >= MAX_ATTEMPTS:
            conn.execute(
                "UPDATE payments SET status='reconciliation_required',error='ProviderLookupExhausted' WHERE id=?",
                (order_id,),
            )
            return False
        conn.execute(
            "UPDATE payments SET poll_attempts=poll_attempts+1,next_poll=? WHERE id=?",
            (time.time() + min(3600, 60 * 2 ** min(row["poll_attempts"], 6)), order_id),
        )
        return True


def failed(order_id, error, *, terminal=False):
    with connect() as conn:
        conn.execute(
            f"UPDATE payments SET error=?,status=CASE WHEN ? THEN 'reconciliation_required' ELSE status END WHERE id=? AND status IN ({STATES})",
            (error, terminal, order_id),
        )
