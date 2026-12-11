"""Remove customer inbox metadata and ephemeral server-news cache."""

import sqlalchemy as sa
from alembic import op

revision = "shop_0022"
down_revision = "shop_0021"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        sa.text(
            "UPDATE v11_notification_deliveries "
            "SET state='cancelled', last_error='browser_push_removed' "
            "WHERE channel='push' AND state IN ('pending', 'in_flight')"
        )
    )
    op.drop_table("v11_push_subscriptions")
    op.drop_table("v11_notification_preferences")
    op.execute(sa.text("DELETE FROM v5_settings WHERE key LIKE 'node_news:%'"))
    op.drop_column("v11_notifications", "read_at")


def downgrade():
    raise RuntimeError("Removed browser-push subscriptions and server-news cache cannot be restored")
