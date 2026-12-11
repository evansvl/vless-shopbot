"""Add provider reconciliation and an append-only normalized payment audit trail."""

from shop_bot.core.money import minor_units


def upgrade(conn):
    if conn.execute("SELECT 1 FROM schema_migrations WHERE version=4").fetchone():
        return
    for statement in (
        "ALTER TABLE payments ADD COLUMN provider_context TEXT",
        "ALTER TABLE payments ADD COLUMN provider_status TEXT",
        "ALTER TABLE payments ADD COLUMN review_required INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE payments ADD COLUMN poll_attempts INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE payments ADD COLUMN next_poll REAL NOT NULL DEFAULT 0",
        """CREATE TABLE payment_events (
            payment_id TEXT NOT NULL REFERENCES payments(id), status TEXT NOT NULL,
            external_id TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(payment_id,status))""",
        "CREATE INDEX payment_poll ON payments(status,next_poll)",
    ):
        conn.execute(statement)
    for table, names in (
        ("users", ("total_spent", "referral_balance", "referral_balance_all")),
        ("plans", ("price",)),
        ("transactions", ("amount_rub",)),
        ("withdrawals", ("amount",)),
    ):
        for name in names:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name}_minor INTEGER NOT NULL DEFAULT 0")
            for row in conn.execute(f"SELECT rowid,{name} FROM {table}").fetchall():
                conn.execute(
                    f"UPDATE {table} SET {name}_minor=? WHERE rowid=?",
                    (minor_units(row[1]), row[0]),
                )
    conn.execute("INSERT INTO schema_migrations VALUES (4)")
