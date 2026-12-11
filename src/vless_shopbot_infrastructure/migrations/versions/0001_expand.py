"""Добавление v5 без изменения исторических таблиц."""

from alembic import op

revision = "v5_0001"
down_revision = None
branch_labels = None
depends_on = None

DDL = [
    "\nCREATE TABLE v5_accounts (\n\tid BIGSERIAL NOT NULL, \n\temail VARCHAR(320), \n\temail_verified BOOLEAN NOT NULL, \n\ttelegram_id BIGINT, \n\tpassword_hash TEXT, \n\tcredit_balance NUMERIC(24, 6) NOT NULL, \n\tbonus_balance NUMERIC(24, 6) NOT NULL, \n\tbonus_reserved NUMERIC(24, 6) NOT NULL, \n\treferrer_id BIGINT, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (email), \n\tUNIQUE (telegram_id)\n)\n\n",
    "\nCREATE TABLE v5_audit (\n\tid VARCHAR(64) NOT NULL, \n\tactor_id BIGINT, \n\taction VARCHAR(80) NOT NULL, \n\ttarget VARCHAR(200) NOT NULL, \n\treason VARCHAR(500) NOT NULL, \n\tdetails JSON NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id)\n)\n\n",
    "\nCREATE TABLE v5_challenges (\n\tid VARCHAR(64) NOT NULL, \n\temail VARCHAR(320) NOT NULL, \n\tdigest VARCHAR(64) NOT NULL, \n\tcontext VARCHAR(128) NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tused BOOLEAN NOT NULL, \n\tPRIMARY KEY (id)\n)\n\n",
    "\nCREATE TABLE v5_legacy_issues (\n\tid VARCHAR(64) NOT NULL, \n\tsource_table VARCHAR(80) NOT NULL, \n\tsource_id VARCHAR(128) NOT NULL, \n\treason VARCHAR(100) NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (source_table, source_id, reason)\n)\n\n",
    "\nCREATE TABLE v5_payment_inbox (\n\tid VARCHAR(64) NOT NULL, \n\tevent_key VARCHAR(200) NOT NULL, \n\tpayload JSON NOT NULL, \n\tstate VARCHAR(32) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (event_key)\n)\n\n",
    "\nCREATE TABLE v5_products (\n\tid VARCHAR(64) NOT NULL, \n\tcode VARCHAR(64) NOT NULL, \n\tname VARCHAR(200) NOT NULL, \n\tdescription TEXT NOT NULL, \n\ttier_level INTEGER NOT NULL, \n\tprice NUMERIC(18, 2) NOT NULL, \n\tcurrency VARCHAR(3) NOT NULL, \n\tincluded_devices INTEGER NOT NULL, \n\textra_device_price NUMERIC(18, 2), \n\tinternal_squad_uuid VARCHAR(36), \n\tavailable BOOLEAN NOT NULL, \n\tversion INTEGER NOT NULL, \n\tcontent JSON NOT NULL, \n\tPRIMARY KEY (id), \n\tCHECK (price > 0 AND included_devices > 0), \n\tUNIQUE (code)\n)\n\n",
    "\nCREATE TABLE v5_security_blocks (\n\tid VARCHAR(64) NOT NULL, \n\tcontext VARCHAR(128) NOT NULL, \n\trule VARCHAR(64) NOT NULL, \n\tcount INTEGER NOT NULL, \n\tthreshold INTEGER NOT NULL, \n\tstarted_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tends_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\trevoked_at TIMESTAMP WITH TIME ZONE, \n\tPRIMARY KEY (id)\n)\n\n",
    "CREATE INDEX ix_v5_security_blocks_context ON v5_security_blocks (context)",
    "\nCREATE TABLE v5_settings (\n\tkey VARCHAR(80) NOT NULL, \n\tvalue JSON NOT NULL, \n\tPRIMARY KEY (key)\n)\n\n",
    "\nCREATE TABLE v5_account_aliases (\n\told_id BIGSERIAL NOT NULL, \n\tcanonical_id BIGINT NOT NULL, \n\tPRIMARY KEY (old_id), \n\tFOREIGN KEY(canonical_id) REFERENCES v5_accounts (id)\n)\n\n",
    "\nCREATE TABLE v5_bonus_ledger (\n\tid VARCHAR(64) NOT NULL, \n\taccount_id BIGINT NOT NULL, \n\toperation VARCHAR(200) NOT NULL, \n\tamount NUMERIC(24, 6) NOT NULL, \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(account_id) REFERENCES v5_accounts (id), \n\tUNIQUE (operation)\n)\n\n",
    "CREATE INDEX ix_v5_bonus_ledger_account_id ON v5_bonus_ledger (account_id)",
    "\nCREATE TABLE v5_jobs (\n\tid VARCHAR(64) NOT NULL, \n\tkey VARCHAR(200) NOT NULL, \n\tkind VARCHAR(40) NOT NULL, \n\taccount_id BIGINT, \n\tpayload JSON NOT NULL, \n\tstate VARCHAR(32) NOT NULL, \n\tattempts INTEGER NOT NULL, \n\tavailable_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tlast_error VARCHAR(100), \n\tPRIMARY KEY (id), \n\tUNIQUE (key), \n\tFOREIGN KEY(account_id) REFERENCES v5_accounts (id)\n)\n\n",
    "\nCREATE TABLE v5_merge_proofs (\n\tid VARCHAR(64) NOT NULL, \n\tsource_id BIGINT NOT NULL, \n\ttarget_id BIGINT NOT NULL, \n\tsecret_hash VARCHAR(64) NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tused BOOLEAN NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(source_id) REFERENCES v5_accounts (id), \n\tFOREIGN KEY(target_id) REFERENCES v5_accounts (id)\n)\n\n",
    "\nCREATE TABLE v5_sessions (\n\tid VARCHAR(64) NOT NULL, \n\taccount_id BIGINT NOT NULL, \n\tcsrf VARCHAR(64) NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tconfirmed_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tmfa_at TIMESTAMP WITH TIME ZONE, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(account_id) REFERENCES v5_accounts (id)\n)\n\n",
    "CREATE INDEX ix_v5_sessions_account_id ON v5_sessions (account_id)",
    "\nCREATE TABLE v5_subscriptions (\n\tid VARCHAR(64) NOT NULL, \n\taccount_id BIGINT NOT NULL, \n\tproduct_id VARCHAR(64), \n\tname VARCHAR(200) NOT NULL, \n\tstatus VARCHAR(40) NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE, \n\tdevices_limit INTEGER NOT NULL, \n\tpanel_uuid VARCHAR(64), \n\tshort_uuid VARCHAR(200), \n\tconnection_url TEXT, \n\tversion INTEGER NOT NULL, \n\tenvironment VARCHAR(30) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(account_id) REFERENCES v5_accounts (id), \n\tFOREIGN KEY(product_id) REFERENCES v5_products (id), \n\tUNIQUE (panel_uuid), \n\tUNIQUE (short_uuid)\n)\n\n",
    "CREATE INDEX ix_v5_subscriptions_account_id ON v5_subscriptions (account_id)",
    "\nCREATE TABLE v5_agreements (\n\tid VARCHAR(64) NOT NULL, \n\taccount_id BIGINT NOT NULL, \n\tsubscription_id VARCHAR(64) NOT NULL, \n\tprovider_id VARCHAR(128), \n\tstate VARCHAR(32) NOT NULL, \n\tconsent_amount NUMERIC(18, 2) NOT NULL, \n\tcurrency VARCHAR(3) NOT NULL, \n\tconsent JSON NOT NULL, \n\tnext_charge_at TIMESTAMP WITH TIME ZONE, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(account_id) REFERENCES v5_accounts (id), \n\tUNIQUE (subscription_id), \n\tFOREIGN KEY(subscription_id) REFERENCES v5_subscriptions (id), \n\tUNIQUE (provider_id)\n)\n\n",
    "\nCREATE TABLE v5_devices (\n\tid VARCHAR(64) NOT NULL, \n\tsubscription_id VARCHAR(64) NOT NULL, \n\tname VARCHAR(200) NOT NULL, \n\tlast_seen_at TIMESTAMP WITH TIME ZONE, \n\trevoked BOOLEAN NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(subscription_id) REFERENCES v5_subscriptions (id)\n)\n\n",
    "\nCREATE TABLE v5_quotes (\n\tid VARCHAR(64) NOT NULL, \n\taccount_id BIGINT NOT NULL, \n\tsubscription_id VARCHAR(64), \n\tsnapshot JSON NOT NULL, \n\texpires_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(account_id) REFERENCES v5_accounts (id), \n\tFOREIGN KEY(subscription_id) REFERENCES v5_subscriptions (id)\n)\n\n",
    "CREATE INDEX ix_v5_quotes_account_id ON v5_quotes (account_id)",
    "\nCREATE TABLE v5_segments (\n\tid VARCHAR(64) NOT NULL, \n\tsubscription_id VARCHAR(64) NOT NULL, \n\torder_id VARCHAR(64), \n\tproduct_id VARCHAR(64) NOT NULL, \n\tstarts_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tends_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tdevices INTEGER NOT NULL, \n\tpaid_value NUMERIC(18, 2) NOT NULL, \n\tprice_basis JSON NOT NULL, \n\tkind VARCHAR(30) NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(subscription_id) REFERENCES v5_subscriptions (id), \n\tUNIQUE (order_id), \n\tFOREIGN KEY(product_id) REFERENCES v5_products (id)\n)\n\n",
    "CREATE INDEX ix_v5_segments_subscription_id ON v5_segments (subscription_id)",
    "\nCREATE TABLE v5_orders (\n\tid VARCHAR(64) NOT NULL, \n\taccount_id BIGINT NOT NULL, \n\tquote_id VARCHAR(64) NOT NULL, \n\tidempotency_key VARCHAR(128) NOT NULL, \n\tstatus VARCHAR(40) NOT NULL, \n\tamount NUMERIC(18, 2) NOT NULL, \n\tcurrency VARCHAR(3) NOT NULL, \n\tsource VARCHAR(20) NOT NULL, \n\tenvironment VARCHAR(30) NOT NULL, \n\tsubscription_id VARCHAR(64), \n\tcreated_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (account_id, idempotency_key), \n\tFOREIGN KEY(account_id) REFERENCES v5_accounts (id), \n\tUNIQUE (quote_id), \n\tFOREIGN KEY(quote_id) REFERENCES v5_quotes (id), \n\tFOREIGN KEY(subscription_id) REFERENCES v5_subscriptions (id)\n)\n\n",
    "CREATE INDEX ix_v5_orders_account_id ON v5_orders (account_id)",
    "\nCREATE TABLE v5_payments (\n\tid VARCHAR(64) NOT NULL, \n\tprovider VARCHAR(32) NOT NULL, \n\tprovider_id VARCHAR(128) NOT NULL, \n\tterminal VARCHAR(64) NOT NULL, \n\tenvironment VARCHAR(30) NOT NULL, \n\torder_id VARCHAR(64) NOT NULL, \n\taccount_id BIGINT NOT NULL, \n\tamount NUMERIC(18, 2) NOT NULL, \n\tcurrency VARCHAR(3) NOT NULL, \n\tfee NUMERIC(24, 8), \n\tfee_currency VARCHAR(5), \n\tnet_usdt NUMERIC(24, 8), \n\tstatus VARCHAR(32) NOT NULL, \n\tpaid_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (provider, terminal, environment, provider_id), \n\tFOREIGN KEY(order_id) REFERENCES v5_orders (id), \n\tFOREIGN KEY(account_id) REFERENCES v5_accounts (id)\n)\n\n",
    "CREATE INDEX ix_v5_payments_account_id ON v5_payments (account_id)",
    "\nCREATE TABLE v5_refunds (\n\tid VARCHAR(64) NOT NULL, \n\tpayment_id VARCHAR(64) NOT NULL, \n\toperation_id VARCHAR(128) NOT NULL, \n\tamount NUMERIC(18, 2) NOT NULL, \n\toccurred_at TIMESTAMP WITH TIME ZONE NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(payment_id) REFERENCES v5_payments (id), \n\tUNIQUE (operation_id)\n)\n\n",
]


def upgrade():
    for statement in DDL:
        op.execute(statement)


def downgrade():
    raise RuntimeError("Удаление финансовых данных запрещено. Откат сохраняет расширение схемы.")
