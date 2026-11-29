import logging

from shop_bot.core.time import parse_date, utcnow
from shop_bot.db import notifications as notification_repo
from shop_bot.db.subscriptions import get_all_keys

log = logging.getLogger(__name__)


def queue_expiry_notifications():
    for key in get_all_keys():
        if key["status"] != "ACTIVE":
            continue
        try:
            expiry = parse_date(key["expiry_date"])
        except (ValueError, TypeError):
            log.warning("operation=expiry subscription_id=%s invalid_date=true", key["key_id"])
            continue
        hours = (expiry - utcnow()).total_seconds() / 3600
        for mark in (72, 48, 24, 1):
            if mark - 1 < hours <= mark:
                dedupe = f"expiry:{key['key_id']}:{key['expiry_date']}:{mark}"
                payload = dict(
                    kind="expiry", key_id=key["key_id"], hours=mark, expiry=key["expiry_date"]
                )
                notification_repo.enqueue(dedupe, key["user_id"], payload)
