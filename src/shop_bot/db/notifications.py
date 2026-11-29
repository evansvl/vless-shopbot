import json
import time
import uuid

from shop_bot.db.session import connect


def enqueue(dedupe, recipient, payload):
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO notifications(dedupe_key,telegram_id,payload) VALUES (?,?,?)",
            (dedupe, recipient, json.dumps(payload)),
        )


def pending(bot_id=None):
    with connect() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM notifications WHERE status='pending' AND next_attempt<=? AND (? IS NULL OR bot_id IS NULL OR bot_id=?) ORDER BY CASE WHEN dedupe_key LIKE 'broadcast:%' THEN 1 ELSE 0 END,id LIMIT 100",
                (time.time(), bot_id, bot_id),
            )
        ]


def claim(notification_id, bot_id):
    token = str(uuid.uuid4())
    with connect(immediate=True) as conn:
        changed = conn.execute(
            "UPDATE notifications SET status='inflight',claim_token=?,bot_id=?,attempts=attempts+1 "
            "WHERE id=? AND status='pending' AND next_attempt<=? AND (bot_id IS NULL OR bot_id=?)",
            (token, bot_id, notification_id, time.time(), bot_id),
        ).rowcount
    return token if changed else None


def finish(notification_id, token, status, *, message_id=None, error=None, delay=0):
    with connect() as conn:
        conn.execute(
            "UPDATE notifications SET status=?,delivered=?,message_id=?,error=?,next_attempt=? "
            "WHERE id=? AND claim_token=? AND status='inflight'",
            (
                status,
                int(status == "sent"),
                message_id,
                error,
                time.time() + delay,
                notification_id,
                token,
            ),
        )


def recover_interrupted():
    """Only call at startup while holding the process instance lock."""
    with connect() as conn:
        conn.execute(
            "UPDATE notifications SET status='uncertain',error='ProcessInterrupted' WHERE status='inflight'"
        )
