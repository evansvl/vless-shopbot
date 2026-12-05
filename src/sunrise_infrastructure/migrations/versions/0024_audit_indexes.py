"""Index the audit log for the operations queue journal; no data is changed."""

from alembic import op

revision = "shop_0024"
down_revision = "shop_0023"
branch_labels = None
depends_on = None


def upgrade():
    # The queue reads the latest «Решено» entries by action, and one record's entries by target.
    op.create_index("ix_v5_audit_action_created_at", "v5_audit", ["action", "created_at"])
    op.create_index("ix_v5_audit_action_target", "v5_audit", ["action", "target"])


def downgrade():
    op.drop_index("ix_v5_audit_action_target", table_name="v5_audit")
    op.drop_index("ix_v5_audit_action_created_at", table_name="v5_audit")
