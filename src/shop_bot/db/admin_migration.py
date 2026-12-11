"""Add durable admin action identities without changing customer/payment records."""


def upgrade(conn):
    if conn.execute("SELECT 1 FROM schema_migrations WHERE version=5").fetchone():
        return
    conn.execute("""CREATE TABLE admin_tariff_saves (
        request_key TEXT PRIMARY KEY, plan_id INTEGER NOT NULL REFERENCES plans(plan_id))""")
    conn.execute("""CREATE TABLE broadcasts (
        id TEXT PRIMARY KEY, payload TEXT NOT NULL, recipients INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("INSERT INTO schema_migrations VALUES (5)")
