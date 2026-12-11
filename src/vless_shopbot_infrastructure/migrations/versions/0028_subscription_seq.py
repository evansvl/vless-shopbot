"""Several subscriptions per customer with a subscription number (plan 6.1, 10.14; spec 5.4).

- `v5_subscriptions.seq`: the subscription number of its customer, «подписка #2». Every existing
  subscription gets 1: until now an account had at most one (`uq_subscription_account`).
- `uq_subscription_account` is replaced by UNIQUE (`account_id`, `seq`); the number is between
  1 and 999 (spec 5.4, item 2: a number above 999 is never issued).
- `v5_accounts.next_subscription_seq`: the number the customer's next subscription gets. It only
  grows and starts after the customer's largest `seq`, 1 without subscriptions.

Rows are not rewritten beyond the new columns. The downgrade restores the one-subscription
constraint and stops with a clear error, before any change, while a customer has several.
"""

from alembic import op
from sqlalchemy import text

revision = "shop_0028"
down_revision = "shop_0027"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE v5_subscriptions ADD COLUMN seq smallint NOT NULL DEFAULT 1")
    op.execute(
        "ALTER TABLE v5_subscriptions ADD CONSTRAINT ck_v5_subscriptions_seq CHECK (seq BETWEEN 1 AND 999)"
    )
    op.execute("ALTER TABLE v5_subscriptions DROP CONSTRAINT uq_subscription_account")
    op.execute(
        "ALTER TABLE v5_subscriptions ADD CONSTRAINT uq_v5_subscriptions_account_seq UNIQUE (account_id, seq)"
    )
    op.execute(
        "ALTER TABLE v5_accounts ADD COLUMN next_subscription_seq smallint NOT NULL DEFAULT 1,"
        " ADD CONSTRAINT ck_v5_accounts_next_subscription_seq"
        " CHECK (next_subscription_seq BETWEEN 1 AND 1000)"
    )
    op.execute(
        """
        UPDATE v5_accounts AS a SET next_subscription_seq = s.last + 1
        FROM (SELECT account_id, max(seq) AS last FROM v5_subscriptions GROUP BY account_id) AS s
        WHERE s.account_id = a.id
        """
    )


def downgrade():
    several = (
        op.get_bind()
        .execute(
            text("SELECT account_id FROM v5_subscriptions GROUP BY account_id HAVING count(*) > 1 LIMIT 1")
        )
        .first()
    )
    if several:
        raise RuntimeError(
            "A customer has several subscriptions; the one-subscription schema cannot hold them."
            " No rows were changed."
        )
    op.execute(
        "ALTER TABLE v5_accounts DROP CONSTRAINT IF EXISTS ck_v5_accounts_next_subscription_seq,"
        " DROP COLUMN IF EXISTS next_subscription_seq"
    )
    op.execute("ALTER TABLE v5_subscriptions DROP CONSTRAINT IF EXISTS uq_v5_subscriptions_account_seq")
    op.execute("ALTER TABLE v5_subscriptions DROP CONSTRAINT IF EXISTS ck_v5_subscriptions_seq")
    op.execute("ALTER TABLE v5_subscriptions ADD CONSTRAINT uq_subscription_account UNIQUE (account_id)")
    op.execute("ALTER TABLE v5_subscriptions DROP COLUMN IF EXISTS seq")
