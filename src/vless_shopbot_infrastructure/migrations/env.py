"""Use only the explicit connection owned by the migration runner."""

from alembic import context

from vless_shopbot_infrastructure.db import Base

connection = context.config.attributes.get("connection")
if connection is None or connection.dialect.name != "postgresql":
    raise RuntimeError("Run migrations through vless_shopbot_infrastructure.migrations.upgrade.")
context.configure(
    connection=connection,
    target_metadata=Base.metadata,
    version_table="v5_alembic_version",
    transaction_per_migration=False,
)
with context.begin_transaction():
    context.run_migrations()
