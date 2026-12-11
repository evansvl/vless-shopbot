"""Transactional PostgreSQL migrations, including the attributed upstream history."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import text


def upgrade(engine):
    """Run the complete upgrade atomically; serialize overlapping installer processes."""
    if engine.dialect.name != "postgresql":
        raise ValueError("The port requires PostgreSQL; the SQLite archive is never migrated here.")
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parent))
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL lock_timeout = '60s'"))
        connection.execute(text("SET LOCAL statement_timeout = '120s'"))
        connection.execute(text("SELECT pg_advisory_xact_lock(826301090126)"))
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
