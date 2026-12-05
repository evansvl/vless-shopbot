"""Durable gateway operations and authenticated normalized payment facts."""

import sqlalchemy as sa
from alembic import op

revision = "shop_0021"
down_revision = "shop_0020"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "shop_checkouts",
        sa.Column("id", sa.String(64), sa.ForeignKey("v5_orders.id"), primary_key=True),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("context", sa.String(64), nullable=False),
        sa.Column("amount_minor", sa.BigInteger, nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("external_id", sa.String(128)),
        sa.Column("url", sa.Text),
        sa.Column("state", sa.String(40), nullable=False),
        sa.Column("review", sa.Boolean, nullable=False),
        sa.Column("provider_status", sa.String(40)),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("next_attempt", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_error", sa.String(100)),
        sa.UniqueConstraint("provider", "external_id"),
    )
    op.create_index("ix_shop_checkouts_state", "shop_checkouts", ["state"])
    op.create_index("ix_shop_checkouts_next_attempt", "shop_checkouts", ["next_attempt"])
    op.create_table(
        "shop_checkout_events",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("checkout_id", sa.String(64), sa.ForeignKey("shop_checkouts.id"), nullable=False),
        sa.Column("status", sa.String(40), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("checkout_id", "status"),
    )
    op.create_index("ix_shop_checkout_events_checkout_id", "shop_checkout_events", ["checkout_id"])


def downgrade():
    raise RuntimeError("Financial history cannot be discarded by an automatic downgrade")
