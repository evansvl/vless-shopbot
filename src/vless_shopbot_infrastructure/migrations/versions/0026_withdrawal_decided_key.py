"""The request key of a withdrawal decision (row 2.6): a repeated cancellation is one.

`v5_withdrawal_requests.decided_key` keeps the `request_key` of the customer's «Отменить
заявку»; the same key again returns the cancelled request instead of `Stale`. No data changes.
"""

from alembic import op

revision = "shop_0026"
down_revision = "shop_0025"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE v5_withdrawal_requests ADD COLUMN IF NOT EXISTS decided_key varchar(128)")


def downgrade():
    op.execute("ALTER TABLE v5_withdrawal_requests DROP COLUMN IF EXISTS decided_key")
