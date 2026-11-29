"""Remove obsolete integration settings from pre-release databases, preserving payment history."""


def upgrade(conn):
    if conn.execute("SELECT 1 FROM schema_migrations WHERE version=3").fetchone():
        return
    # Historical identifiers are used only to delete obsolete credentials, never at runtime.
    keys = (
        "yookassa_shop_id",
        "yookassa_secret_key",
        "receipt_email",
        "sbp_enabled",
        "ton_wallet_address",
        "tonapi_key",
    )
    conn.executemany("DELETE FROM bot_settings WHERE key=?", [(key,) for key in keys])
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chain_receipts'"
    ).fetchone():
        conn.execute("ALTER TABLE chain_receipts RENAME TO archive_chain_receipts")
    conn.execute("INSERT INTO schema_migrations VALUES (3)")
