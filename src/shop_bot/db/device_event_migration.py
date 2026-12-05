"""Add the authenticated device-event ledger without altering notification delivery data."""


def upgrade(conn):
    if conn.execute("SELECT 1 FROM schema_migrations WHERE version=6").fetchone():
        return
    conn.execute(
        """CREATE TABLE device_events (
            event_key TEXT PRIMARY KEY, subscription_id INTEGER NOT NULL REFERENCES subscriptions(id),
            event TEXT NOT NULL, happened_at TEXT NOT NULL, hwid TEXT NOT NULL)"""
    )
    conn.execute(
        "CREATE INDEX device_events_user ON device_events(subscription_id,event,happened_at)"
    )
    conn.execute("INSERT INTO schema_migrations VALUES (6)")
