"""Persist the Telegram Stars amount alongside the order's accounting amount."""

import sqlalchemy as sa
from alembic import op

revision = "shop_0023"
down_revision = "shop_0022"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("shop_checkouts", sa.Column("provider_amount", sa.BigInteger))
    op.add_column("shop_checkouts", sa.Column("provider_currency", sa.String(3)))


def downgrade():
    raise RuntimeError("Settled payment amounts cannot be discarded by an automatic downgrade")
