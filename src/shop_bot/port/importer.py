"""Non-destructive, repeatable cutover from the current application database."""

import hashlib
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import func, select, text

from shop_bot.db.session import connect
from vless_shopbot_infrastructure.db import Account, Block, Product, Setting, now


def initialize(database):
    """Do not guess identities or replay financial operations from another schema."""
    with database.transaction() as session:
        marker = session.get(Setting, "application_instance")
        if marker:
            return marker.value["id"]
    with connect() as source:
        if any(
            source.execute("SELECT count(*) FROM " + name).fetchone()[0]
            for name in (
                "subscriptions",
                "payments",
                "transactions",
                "withdrawals",
                "notifications",
            )
        ):
            raise ValueError(
                "Existing subscriptions or financial history require an explicit reviewed import; the original database was not changed"
            )
        users = [dict(row) for row in source.execute("SELECT * FROM users")]
        plans = [dict(row) for row in source.execute("SELECT * FROM plans")]
        configuration = dict(source.execute("SELECT key,value FROM bot_settings"))
    if plans:
        raise ValueError(
            "Existing tariffs require an explicit reviewed catalog import; the original database was not changed"
        )
    fingerprint = hashlib.sha256(
        str(sorted((row["id"], row["telegram_id"]) for row in users)).encode()
    ).hexdigest()
    with database.transaction() as session:
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended('shopbot:initial-import',0))")
        )
        marker = session.get(Setting, "application_instance")
        if marker:
            if marker.value.get("source_fingerprint") != fingerprint:
                raise ValueError(
                    "The source identity snapshot changed after import; do not start two commerce runtimes"
                )
            return marker.value["id"]
        if session.scalar(select(func.count()).select_from(Account)) or session.scalar(
            select(func.count()).select_from(Product)
        ):
            raise ValueError("Refusing to merge a populated unrecognized target database")
        instance_id = str(uuid4())
        for user in users:
            session.add(
                Account(
                    id=user["id"],
                    telegram_id=user["telegram_id"],
                    telegram_username=user.get("username"),
                    bonus_balance=Decimal(user.get("referral_balance_minor") or 0) / 100,
                    credit_currency="RUB",
                    credit_provenance="application_import",
                )
            )
        session.flush()
        for user in users:
            if user.get("referred_by"):
                account = session.get(Account, user["id"])
                referrer = session.scalar(
                    select(Account).where(Account.telegram_id == user["referred_by"])
                )
                if referrer and referrer.id != account.id:
                    account.referrer_id = referrer.id
            if user.get("trial_used"):
                session.add(
                    Setting(
                        key="trial-used:" + str(user["id"]),
                        value={"source": "previous_application"},
                    )
                )
            if user.get("is_banned"):
                session.add(
                    Block(
                        context="account:" + str(user["id"]),
                        rule="admin_ban",
                        count=1,
                        threshold=1,
                        ends_at=now() + timedelta(days=36500),
                    )
                )
        session.execute(
            text(
                "SELECT setval(pg_get_serial_sequence('v5_accounts','id'), GREATEST(COALESCE((SELECT max(id) FROM v5_accounts),0),1), EXISTS(SELECT 1 FROM v5_accounts))"
            )
        )
        defaults = {
            "application_instance": {
                "id": instance_id,
                "source_fingerprint": fingerprint,
                "source": "sqlite-reviewed-empty-commerce",
            },
            "recurring": {"enabled": False},
            "retention": {"enabled": False, "days_after_expiry": 30},
            "periods": [{"days": 30, "months": "1", "discount_percent": "0"}],
            "discounts": {
                "referrals_enabled": configuration.get("enable_referrals") == "true",
                "cap": "100",
                "bonus_cap": "100",
                "secondary": [],
                "referral_percent": configuration.get("referral_percentage") or "0",
                "referral_welcome": {
                    "enabled": configuration.get("enable_referrals") == "true",
                    "percent": configuration.get("referral_discount") or "0",
                },
            },
        }
        for key, value in defaults.items():
            session.add(Setting(key=key, value=value))
        from shop_bot.db.settings import ENV_KEYS
        from shop_bot.services.settings import BOOLEAN_KEYS, SECRET_KEYS, TEXT_KEYS

        for key, value in configuration.items():
            if key in ENV_KEYS | BOOLEAN_KEYS | SECRET_KEYS | TEXT_KEYS | {"panel_password_hash"}:
                session.add(Setting(key="site:" + key, value={"value": value}))
        return instance_id
