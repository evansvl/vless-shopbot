"""Queue each broadcast once, using the existing notification outbox."""

import json
from uuid import UUID

from shop_bot.core.exceptions import ServiceError
from shop_bot.db.session import connect
from shop_bot.port.context import current


def queue(campaign_id, payload):
    if runtime := current():
        return runtime.web.broadcast(campaign_id, payload)
    try:
        campaign_id = str(UUID(campaign_id))
    except (ValueError, TypeError, AttributeError):
        raise ServiceError("Откройте форму рассылки заново.") from None
    text = payload.get("text")
    if not payload.get("source_message_id") and (
        not isinstance(text, str) or not text.strip() or len(text) > 4000
    ):
        raise ServiceError("Введите текст рассылки: от 1 до 4000 символов.")
    payload = payload | {"kind": "broadcast", "campaign_id": campaign_id}
    with connect(immediate=True) as conn:
        if conn.execute("SELECT 1 FROM broadcasts WHERE id=?", (campaign_id,)).fetchone():
            return campaign_id
        users = conn.execute(
            "SELECT telegram_id FROM users WHERE coalesce(is_banned,0)=0"
        ).fetchall()
        encoded = json.dumps(payload)
        conn.execute(
            "INSERT INTO broadcasts(id,payload,recipients) VALUES (?,?,?)",
            (campaign_id, encoded, len(users)),
        )
        conn.executemany(
            "INSERT INTO notifications(dedupe_key,telegram_id,payload) VALUES (?,?,?)",
            [(f"broadcast:{campaign_id}:{u[0]}", u[0], encoded) for u in users],
        )
    return campaign_id


def list_campaigns():
    if runtime := current():
        return runtime.web.broadcasts()
    with connect() as conn:
        rows = conn.execute(
            "SELECT * FROM broadcasts ORDER BY created_at DESC,id DESC LIMIT 20"
        ).fetchall()
        result = []
        for row in rows:
            counts = dict(
                conn.execute(
                    "SELECT status,count(*) FROM notifications WHERE dedupe_key LIKE ? GROUP BY status",
                    (f"broadcast:{row['id']}:%",),
                )
            )
            result.append(
                dict(
                    row,
                    sent=counts.get("sent", 0),
                    failed=counts.get("failed", 0),
                    uncertain=counts.get("uncertain", 0),
                    pending=counts.get("pending", 0) + counts.get("inflight", 0),
                )
            )
        return result
