def upgrade(conn):
    if conn.execute("SELECT 1 FROM schema_migrations WHERE version=2").fetchone():
        return
    statements = [
        "ALTER TABLE notifications ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'",
        "ALTER TABLE notifications ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE notifications ADD COLUMN next_attempt REAL NOT NULL DEFAULT 0",
        "ALTER TABLE notifications ADD COLUMN message_id INTEGER",
        "ALTER TABLE notifications ADD COLUMN error TEXT",
        "ALTER TABLE notifications ADD COLUMN claim_token TEXT",
        "ALTER TABLE notifications ADD COLUMN bot_id INTEGER",
        # Old unsent flags cannot distinguish a lost acknowledgement from an unsent message.
        "UPDATE notifications SET status=CASE WHEN delivered=1 THEN 'sent' ELSE 'uncertain' END",
        "CREATE INDEX notification_ready ON notifications(status,next_attempt,id)",
        "ALTER TABLE payments ADD COLUMN checkout_key TEXT",
        "CREATE UNIQUE INDEX payment_checkout_key ON payments(checkout_key)",
        "ALTER TABLE payments ADD COLUMN invoice_url TEXT",
        "ALTER TABLE payments ADD COLUMN next_attempt REAL NOT NULL DEFAULT 0",
        "ALTER TABLE payments ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE provisioning_operations ADD COLUMN remote_id INTEGER",
        "ALTER TABLE provisioning_operations ADD COLUMN financials TEXT NOT NULL DEFAULT '{}'",
        "ALTER TABLE subscriptions ADD COLUMN desired_status TEXT",
        "ALTER TABLE subscriptions ADD COLUMN access_revision INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE provisioning_operations ADD COLUMN access_revision INTEGER NOT NULL DEFAULT 0",
        """CREATE TABLE fsm_storage (
            storage_key TEXT PRIMARY KEY, state TEXT, data TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
    ]
    for statement in statements:
        conn.execute(statement)
    conn.execute("DELETE FROM leases")
    conn.execute("INSERT INTO schema_migrations VALUES (2)")
