"""Versioned SQLite migrations. Archives are data only, never runtime backends."""

import logging
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from shop_bot.core.config import get_settings
from shop_bot.db.admin_migration import upgrade as admin_upgrade
from shop_bot.db.backup import atomic_backup
from shop_bot.db.device_event_migration import upgrade as device_event_upgrade
from shop_bot.db.payment_cleanup_migration import upgrade as cleanup_payments
from shop_bot.db.payment_lifecycle_migration import upgrade as payment_lifecycle
from shop_bot.db.readiness_migration import upgrade
from shop_bot.db.session import connect

log = logging.getLogger(__name__)

SCHEMA = [
    """CREATE TABLE users (
        id INTEGER PRIMARY KEY, telegram_id INTEGER NOT NULL UNIQUE, username TEXT,
        total_spent REAL NOT NULL DEFAULT 0, total_months INTEGER NOT NULL DEFAULT 0,
        trial_used INTEGER NOT NULL DEFAULT 0, agreed_to_terms INTEGER NOT NULL DEFAULT 0,
        registration_date TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, is_banned INTEGER DEFAULT 0,
        referred_by INTEGER, referral_balance REAL NOT NULL DEFAULT 0,
        referral_balance_all REAL NOT NULL DEFAULT 0)""",
    """CREATE TABLE plans (
        plan_id INTEGER PRIMARY KEY, plan_name TEXT NOT NULL, months INTEGER NOT NULL CHECK(months>0),
        price REAL NOT NULL CHECK(price>0), service_name TEXT NOT NULL DEFAULT 'VPN',
        traffic_limit_bytes INTEGER NOT NULL DEFAULT 0 CHECK(traffic_limit_bytes>=0),
        device_limit INTEGER NOT NULL DEFAULT 0 CHECK(device_limit>=0),
        internal_squads TEXT NOT NULL DEFAULT '[]', enabled INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE subscriptions (
        id INTEGER PRIMARY KEY, local_user_id INTEGER NOT NULL REFERENCES users(id),
        plan_id INTEGER REFERENCES plans(plan_id), remnawave_user_id INTEGER UNIQUE,
        remote_username TEXT UNIQUE, subscription_url TEXT, service_name TEXT NOT NULL DEFAULT 'VPN',
        expiry_date TEXT NOT NULL, created_date TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        status TEXT NOT NULL DEFAULT 'needs_relink', short_uuid TEXT,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE INDEX subscriptions_user ON subscriptions(local_user_id)""",
    """CREATE TABLE IF NOT EXISTS transactions (
        transaction_id INTEGER PRIMARY KEY, payment_id TEXT NOT NULL UNIQUE, username TEXT,
        user_id INTEGER NOT NULL, status TEXT NOT NULL, amount_rub REAL NOT NULL,
        amount_currency REAL, currency_name TEXT, payment_method TEXT, metadata TEXT,
        created_date TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE payments (
        id TEXT PRIMARY KEY, local_user_id INTEGER NOT NULL REFERENCES users(id),
        provider TEXT NOT NULL, provider_id TEXT, amount_minor INTEGER NOT NULL CHECK(amount_minor>=0),
        currency TEXT NOT NULL DEFAULT 'RUB', status TEXT NOT NULL DEFAULT 'pending',
        metadata TEXT NOT NULL, error TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(provider,provider_id))""",
    """CREATE TABLE provisioning_operations (
        payment_id TEXT PRIMARY KEY REFERENCES payments(id), subscription_id INTEGER REFERENCES subscriptions(id),
        remote_username TEXT NOT NULL, target_expiry TEXT NOT NULL,
        plan_snapshot TEXT NOT NULL, completed INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE trials (
        local_user_id INTEGER PRIMARY KEY REFERENCES users(id), payment_id TEXT NOT NULL UNIQUE REFERENCES payments(id))""",
    """CREATE TABLE leases (name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires REAL NOT NULL)""",
    """CREATE TABLE notifications (
        id INTEGER PRIMARY KEY, dedupe_key TEXT NOT NULL UNIQUE, telegram_id INTEGER NOT NULL,
        payload TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT)""",
    """CREATE TABLE IF NOT EXISTS support_threads (user_id INTEGER PRIMARY KEY, thread_id INTEGER NOT NULL UNIQUE)""",
    """CREATE TABLE withdrawals (id INTEGER PRIMARY KEY, telegram_id INTEGER NOT NULL REFERENCES users(telegram_id), amount REAL NOT NULL, details TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE login_attempts (address TEXT PRIMARY KEY, failures INTEGER NOT NULL, until REAL NOT NULL)""",
    "CREATE INDEX payments_user_status ON payments(local_user_id,status)",
    "CREATE INDEX payments_recovery ON payments(status,created_at)",
    "CREATE INDEX operations_subscription ON provisioning_operations(subscription_id)",
    "CREATE INDEX notifications_delivery ON notifications(delivered,id)",
    "CREATE INDEX support_thread_lookup ON support_threads(thread_id)",
    "CREATE UNIQUE INDEX withdrawals_pending ON withdrawals(telegram_id) WHERE status='pending'",
]


def initialize_db():
    path = get_settings().database_path
    path.parent.mkdir(parents=True, exist_ok=True)
    # Back up once before touching any existing unversioned database, using SQLite's online API.
    if path.exists() and path.stat().st_size:
        with closing(sqlite3.connect(path)) as source:
            versioned = source.execute(
                "SELECT 1 FROM sqlite_master WHERE name='schema_migrations'"
            ).fetchone()
            backup = Path(str(path) + ".pre-remnawave.bak")
            if not versioned and not backup.exists():
                atomic_backup(path, backup)
    with connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    with connect(immediate=True) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY)")
        version = conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0]
        if version is not None and version > 6:
            raise ValueError("Database schema is newer than this application; do not downgrade")
        if conn.execute("SELECT 1 FROM schema_migrations WHERE version=1").fetchone():
            upgrade(conn)
            cleanup_payments(conn)
            payment_lifecycle(conn)
            admin_upgrade(conn)
            device_event_upgrade(conn)
            return
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for name in ("users", "plans", "vpn_keys", "xui_hosts"):
            if name in tables:
                conn.execute(f"ALTER TABLE {name} RENAME TO archive_{name}")
        if "plans" in tables:
            # The historical FK targets a non-unique column and is invalid SQLite schema.
            # Copy every archived row verbatim before replacing only its broken schema.
            conn.execute("CREATE TABLE archive_plan_rows AS SELECT * FROM archive_plans")
            conn.execute("DROP TABLE archive_plans")
            conn.execute("ALTER TABLE archive_plan_rows RENAME TO archive_plans")
        if "transactions" in tables:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(transactions)")}
            if not {"payment_id", "status", "username"} <= cols:
                conn.execute("ALTER TABLE transactions RENAME TO archive_transactions")
        for statement in SCHEMA:
            conn.execute(statement)
        if "users" in tables:
            old = {r[1] for r in conn.execute("PRAGMA table_info(archive_users)")}
            new = {r[1] for r in conn.execute("PRAGMA table_info(users)")} - {"id"}
            columns = ",".join(sorted(old & new))
            conn.execute(f"INSERT INTO users ({columns}) SELECT {columns} FROM archive_users")
        if "plans" in tables:
            conn.execute("""INSERT INTO plans(plan_id,plan_name,months,price,service_name)
                SELECT plan_id,plan_name,months,price,host_name FROM archive_plans
                WHERE months>0 AND price>0""")
        if "vpn_keys" in tables:
            conn.execute("""INSERT INTO subscriptions(id,local_user_id,service_name,expiry_date,created_date)
                SELECT k.key_id,u.id,k.host_name,COALESCE(k.expiry_date,strftime('%Y-%m-%dT%H:%M:%f+00:00','now')),k.created_date
                FROM archive_vpn_keys k JOIN users u ON u.telegram_id=k.user_id""")
            zone = ZoneInfo(get_settings().legacy_timezone)
            for row in conn.execute(
                "SELECT id,expiry_date,created_date FROM subscriptions"
            ).fetchall():
                dates = []
                for value in (row["expiry_date"], row["created_date"]):
                    parsed = datetime.fromisoformat(value)
                    if parsed.tzinfo is None:
                        alternatives = {
                            parsed.replace(tzinfo=zone, fold=fold).astimezone(ZoneInfo("UTC"))
                            for fold in (0, 1)
                            if parsed.replace(tzinfo=zone, fold=fold)
                            .astimezone(ZoneInfo("UTC"))
                            .astimezone(zone)
                            .replace(tzinfo=None)
                            == parsed
                        }
                        if len(alternatives) != 1:
                            raise ValueError(
                                "Ambiguous/nonexistent legacy timestamp; correct archived source dates or LEGACY_TIMEZONE before retrying"
                            )
                        parsed = parsed.replace(tzinfo=zone)
                    dates.append(parsed.astimezone(ZoneInfo("UTC")).isoformat())
                conn.execute(
                    "UPDATE subscriptions SET expiry_date=?,created_date=? WHERE id=?",
                    (*dates, row["id"]),
                )
        defaults = {
            "panel_login": "admin",
            "trial_enabled": "true",
            "trial_duration_days": "3",
            "enable_referrals": "true",
            "referral_percentage": "10",
            "referral_discount": "5",
            "minimum_withdrawal": "100",
            "force_subscription": "true",
            "android_url": "https://telegra.ph/Instrukciya-Android-11-09",
            "windows_url": "https://telegra.ph/Instrukciya-Windows-11-09",
            "ios_url": "https://telegra.ph/Instrukcii-ios-11-09",
            "linux_url": "https://telegra.ph/Instrukciya-Linux-11-09",
        }
        conn.executemany("INSERT OR IGNORE INTO bot_settings VALUES (?,?)", defaults.items())
        conn.execute("INSERT INTO schema_migrations VALUES (1)")
        upgrade(conn)
        cleanup_payments(conn)
        payment_lifecycle(conn)
        admin_upgrade(conn)
        device_event_upgrade(conn)
    log.info("Database migration complete version=6")
