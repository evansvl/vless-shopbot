"""Keep one subscription identity per account without discarding historical rows."""

import sqlalchemy as sa
from alembic import op

revision = "shop_0020"
down_revision = "v11_0019"
branch_labels = None
depends_on = None


def upgrade():
    duplicates = (
        op.get_bind()
        .execute(
            sa.text("SELECT account_id FROM v5_subscriptions GROUP BY account_id HAVING count(*) > 1 LIMIT 1")
        )
        .first()
    )
    if duplicates:
        raise RuntimeError("Multiple subscriptions require explicit reconciliation; no rows were deleted.")
    op.create_unique_constraint("uq_subscription_account", "v5_subscriptions", ["account_id"])


def downgrade():
    raise RuntimeError("Removing the one-subscription invariant requires an explicit migration.")
