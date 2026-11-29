"""Persist device activity and admin alerts together; never mutate remote access."""

import hashlib
import json

from shop_bot.core.time import parse_date
from shop_bot.db.session import connect
from shop_bot.db.settings import get_setting
from shop_bot.integrations.remnawave.webhooks import verify


def accept(raw, signature):
    event = verify(raw, signature, get_setting("remnawave_webhook_secret") or "")
    if event is None:
        return
    timestamp = parse_date(event.timestamp).isoformat()
    hwid = event.data.hwidUserDevice.hwid
    identity = json.dumps([event.event, timestamp, event.data.user.id, hwid], ensure_ascii=False)
    key = hashlib.sha256(identity.encode()).hexdigest()
    admins = {
        int(v.strip())
        for v in (get_setting("admin_telegram_id") or "").split(",")
        if v.strip().isdigit()
    }
    with connect(immediate=True) as conn:
        user = conn.execute(
            "SELECT s.id,u.telegram_id,u.username FROM subscriptions s "
            "JOIN users u ON u.id=s.local_user_id WHERE s.remnawave_user_id=?",
            (event.data.user.id,),
        ).fetchone()
        if not user:
            return
        inserted = conn.execute(
            "INSERT OR IGNORE INTO device_events VALUES (?,?,?,?,?)",
            (key, user["id"], event.event, timestamp, hwid),
        ).rowcount
        if not inserted:
            return
        month = timestamp[:7]
        counts = conn.execute(
            "SELECT count(*),coalesce(sum(substr(e.happened_at,1,7)=?),0) "
            "FROM device_events e JOIN subscriptions s ON s.id=e.subscription_id "
            "JOIN users u ON u.id=s.local_user_id WHERE u.telegram_id=? AND e.event=?",
            (month, user["telegram_id"], "user_hwid_devices.deleted"),
        ).fetchone()
        payload = dict(
            kind="device_deleted" if event.event.endswith(".deleted") else "device_added",
            username=user["username"],
            user_id=user["telegram_id"],
            hwid=hwid,
            month_count=counts[1],
            total_count=counts[0],
            timestamp=timestamp,
        )
        conn.executemany(
            "INSERT INTO notifications(dedupe_key,telegram_id,payload) VALUES (?,?,?)",
            [(f"device:{key}:{admin}", admin, json.dumps(payload)) for admin in admins],
        )
