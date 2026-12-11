"""Support through the bot as tickets (plan 6.1 `shop_0029_support_tickets`, row 3.6a; spec 8.7).

- `v5_support_counters`: the next ticket number per bot («Обращение #12»); standalone has one
  bot, `shop`. A row appears with the first ticket and is moved under its row lock.
- `v5_support_tickets`: one ticket of a customer (`v5_accounts`); at most one that is not
  closed per customer. Standalone has no hand-over to the platform, so the escalation columns
  of spec 3.3 are not here.
- `v5_support_messages`: the messages of a ticket, text or caption and the Telegram `file_id`
  of a photo or file (files are not copied). `request_key` makes a repeated update one message;
  `delivered_at` or `delivery_error` say what happened to an answer of the team.

The old topics of the support bot (`support_threads` in SQLite) are not touched. No existing
row changes, so the downgrade only drops the new tables.
"""

from alembic import op

revision = "shop_0029"
down_revision = "shop_0028"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        """
        CREATE TABLE v5_support_counters (
            bot_id varchar(64) PRIMARY KEY,
            next_ticket_seq integer NOT NULL,
            CONSTRAINT ck_v5_support_counters_next CHECK (next_ticket_seq >= 1)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE v5_support_tickets (
            id uuid PRIMARY KEY,
            account_id bigint NOT NULL REFERENCES v5_accounts (id),
            seq integer NOT NULL,
            status varchar(16) NOT NULL,
            team_notified_at timestamptz,
            created_at timestamptz NOT NULL,
            last_message_at timestamptz NOT NULL,
            closed_at timestamptz,
            CONSTRAINT uq_v5_support_tickets_seq UNIQUE (seq),
            CONSTRAINT ck_v5_support_tickets_seq CHECK (seq >= 1),
            CONSTRAINT ck_v5_support_tickets_status
                CHECK (status IN ('open', 'answered', 'closed')),
            CONSTRAINT ck_v5_support_tickets_closed
                CHECK ((status = 'closed') = (closed_at IS NOT NULL))
        )
        """
    )
    # One ticket in work per customer: a new message joins it (spec 8.7).
    op.execute(
        "CREATE UNIQUE INDEX uq_v5_support_tickets_open ON v5_support_tickets (account_id)"
        " WHERE status <> 'closed'"
    )
    # The daily limit of new tickets and the customer's list.
    op.execute(
        "CREATE INDEX ix_v5_support_tickets_account_created ON v5_support_tickets (account_id, created_at)"
    )
    # The web panel lists tickets by status, latest message first.
    op.execute(
        "CREATE INDEX ix_v5_support_tickets_status ON v5_support_tickets (status, last_message_at DESC)"
    )
    op.execute(
        """
        CREATE TABLE v5_support_messages (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            ticket_id uuid NOT NULL REFERENCES v5_support_tickets (id) ON DELETE CASCADE,
            author varchar(8) NOT NULL,
            author_name varchar(200),
            body text,
            tg_file_id text,
            request_key varchar(200),
            delivered_at timestamptz,
            delivery_error varchar(100),
            created_at timestamptz NOT NULL,
            CONSTRAINT ck_v5_support_messages_author CHECK (author IN ('user', 'team')),
            CONSTRAINT ck_v5_support_messages_body
                CHECK (body IS NULL OR length(body) BETWEEN 1 AND 4000),
            CONSTRAINT ck_v5_support_messages_content
                CHECK (body IS NOT NULL OR tg_file_id IS NOT NULL),
            CONSTRAINT ck_v5_support_messages_user
                CHECK (author = 'team' OR (author_name IS NULL AND delivered_at IS NULL
                                           AND delivery_error IS NULL)),
            CONSTRAINT ck_v5_support_messages_team_file
                CHECK (author = 'user' OR tg_file_id IS NULL)
        )
        """
    )
    op.execute("CREATE INDEX ix_v5_support_messages_ticket ON v5_support_messages (ticket_id, id)")
    op.execute(
        "CREATE UNIQUE INDEX uq_v5_support_messages_request_key"
        " ON v5_support_messages (request_key) WHERE request_key IS NOT NULL"
    )


def downgrade():
    op.execute("DROP TABLE IF EXISTS v5_support_messages")
    op.execute("DROP TABLE IF EXISTS v5_support_tickets")
    op.execute("DROP TABLE IF EXISTS v5_support_counters")
