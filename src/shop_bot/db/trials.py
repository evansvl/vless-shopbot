"""Transactional trial claims and their recoverable payment order."""

import json

from shop_bot.core.exceptions import ServiceError
from shop_bot.db.session import connect


def create_trial_order(telegram_id, plan, days, new_id):
    with connect(immediate=True) as conn:
        user = conn.execute("SELECT * FROM users WHERE telegram_id=?", (telegram_id,)).fetchone()
        if not user or user["is_banned"] or user["trial_used"]:
            raise ServiceError("Вы уже использовали бесплатный пробный период.")
        previous = conn.execute(
            "SELECT payment_id FROM trials WHERE local_user_id=?", (user["id"],)
        ).fetchone()
        if previous:
            return previous[0]
        metadata = json.dumps(dict(plan=plan, action="new", key_id=0, trial_days=days), default=str)
        conn.execute(
            "INSERT INTO payments(id,local_user_id,provider,amount_minor,status,metadata) VALUES (?,?,'trial',0,'paid',?)",
            (new_id, user["id"], metadata),
        )
        conn.execute("INSERT INTO trials VALUES (?,?)", (user["id"], new_id))
        return new_id
