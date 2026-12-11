"""Main and referral balances, their journals, payout details and withdrawal requests (row 2.6).

Spec 4.13, 4.14 and tables 3.3 in the engine's naming:

- `v5_accounts`: `balance_kop` (main balance, never below zero) and `referral_balance_kop`;
- `v5_orders` is the payment of spec 3.3: `kind` topup, `pay_method` balance, `then_pay` with
  its `then_pay_state`, `balance_shortfall_kop` and `refunded_kop`;
- `v5_bonus_ledger` keeps its rows and its `operation` key and gets the fields of spec
  `bonus_ledger`: `kind`, `payment_id`, `level`, `ref`, `comment`, `created_by`;
- new `v5_balance_ledger`, `v5_payment_refund_events`, `v5_referral_ledger`,
  `v5_payout_details` and `v5_withdrawal_requests`.

The cash credit of the old engine (`v5_accounts.credit_balance`, journal `v5_credit_ledger`)
moves into the main balance as one system `adjustment` per customer (created_by NULL) and leaves
a `balance_transfer` row in the credit journal, so both journals still add up to their balances.
Before any change the migration stops with a clear error if a credit is not in rubles, is not
a whole number of kopecks, is negative, or has a reservation. If a non-zero credit was moved,
`balance.enabled` is switched on (`site:shop.balance.enabled`, settings map of row 2.1), so the
money can be spent and the documents keep their balance sections. Bonuses are not touched.
"""

from decimal import Decimal
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "shop_0025"
down_revision = "shop_0024"
branch_labels = None
depends_on = None

TRANSFER_REF = "credit_balance"
TRANSFER_COMMENT = "Денежный остаток перенесён в основной баланс при обновлении до 3.0.0"
BALANCE_SETTING = "site:shop.balance.enabled"


def _credits(bind):
    """Accounts with a cash credit or a reservation, locked until the end of the upgrade."""
    return bind.execute(
        sa.text(
            "SELECT id, credit_balance, credit_reserved, credit_currency FROM v5_accounts"
            " WHERE credit_balance <> 0 OR credit_reserved <> 0 ORDER BY id FOR UPDATE"
        )
    ).all()


def _check(rows):
    """Raises before any change when a credit cannot move into the main balance as it is."""
    problems = []
    for account_id, balance, reserved, currency in rows:
        if reserved != 0:
            problems.append(f"#{account_id}: зарезервировано {reserved} (credit_reserved)")
        if balance < 0:
            problems.append(f"#{account_id}: отрицательный остаток {balance}")
        elif balance > 0 and currency != "RUB":
            problems.append(f"#{account_id}: остаток {balance} в валюте {currency or 'не указана'}")
        elif balance * 100 != (balance * 100).to_integral_value():
            problems.append(f"#{account_id}: остаток {balance} не делится на целые копейки")
    if problems:
        raise RuntimeError(
            "Обновление остановлено до изменений: денежный остаток (credit_balance) нельзя "
            "перенести в основной баланс. Нужны рубли, целые копейки и ноль в резерве. "
            "Исправьте остатки в старой версии и запустите обновление снова. " + "; ".join(problems)
        )


def _schema():
    op.execute(
        """
        ALTER TABLE v5_accounts
            ADD COLUMN balance_kop bigint NOT NULL DEFAULT 0,
            ADD COLUMN referral_balance_kop bigint NOT NULL DEFAULT 0,
            ADD CONSTRAINT ck_v5_accounts_balance_kop CHECK (balance_kop >= 0)
        """
    )
    op.execute(
        """
        ALTER TABLE v5_orders
            ADD COLUMN kind varchar(16),
            ADD COLUMN pay_method varchar(16),
            ADD COLUMN then_pay json,
            ADD COLUMN then_pay_state varchar(16),
            ADD COLUMN balance_shortfall_kop bigint NOT NULL DEFAULT 0,
            ADD COLUMN refunded_kop bigint NOT NULL DEFAULT 0,
            ADD CONSTRAINT ck_v5_orders_kind CHECK (kind IS NULL OR kind = 'topup'),
            ADD CONSTRAINT ck_v5_orders_pay_method
                CHECK (pay_method IS NULL OR pay_method = 'balance'),
            ADD CONSTRAINT ck_v5_orders_then_pay CHECK (
                (then_pay IS NULL) = (then_pay_state IS NULL)
                AND (then_pay IS NULL OR kind = 'topup')
                AND (then_pay_state IS NULL
                     OR then_pay_state IN ('waiting', 'due', 'done', 'kept', 'notify'))
            ),
            ADD CONSTRAINT ck_v5_orders_balance_shortfall CHECK (
                balance_shortfall_kop >= 0
                AND (coalesce(kind, '') = 'topup' OR balance_shortfall_kop = 0)
            ),
            ADD CONSTRAINT ck_v5_orders_refunded CHECK (refunded_kop >= 0)
        """
    )
    # Pending «top up and pay» of a customer, and the worker's pass over due and untold ones.
    op.execute(
        "CREATE INDEX ix_v5_orders_then_pay_open ON v5_orders (account_id)"
        " WHERE then_pay_state IN ('waiting', 'due', 'notify')"
    )
    op.execute(
        """
        ALTER TABLE v5_bonus_ledger
            ADD COLUMN kind varchar(24),
            ADD COLUMN payment_id varchar(64) REFERENCES v5_orders (id),
            ADD COLUMN level smallint,
            ADD COLUMN ref text,
            ADD COLUMN comment text,
            ADD COLUMN created_by varchar(64),
            ADD CONSTRAINT ck_v5_bonus_ledger_kind CHECK (
                kind IS NULL OR kind IN ('referral', 'referral_reversal', 'referral_restore',
                                         'spend', 'spend_release', 'spend_late')
            ),
            ADD CONSTRAINT ck_v5_bonus_ledger_level CHECK (level IS NULL OR level BETWEEN 1 AND 3)
        """
    )
    op.execute(
        "CREATE INDEX ix_v5_bonus_ledger_payment ON v5_bonus_ledger (payment_id) WHERE payment_id IS NOT NULL"
    )
    op.execute(
        """
        CREATE TABLE v5_balance_ledger (
            id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            account_id bigint NOT NULL REFERENCES v5_accounts (id),
            kind varchar(16) NOT NULL,
            amount_kop bigint NOT NULL,
            payment_id varchar(64) REFERENCES v5_orders (id),
            ref text,
            comment text,
            created_by varchar(64),
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT ck_v5_balance_ledger_amount CHECK (amount_kop <> 0),
            CONSTRAINT ck_v5_balance_ledger_kind CHECK (
                (kind IN ('topup', 'refund', 'dispute_won') AND amount_kop > 0)
                OR (kind IN ('charge', 'reversal') AND amount_kop < 0)
                OR kind = 'adjustment'
            ),
            CONSTRAINT ck_v5_balance_ledger_payment
                CHECK ((kind = 'adjustment') = (payment_id IS NULL)),
            CONSTRAINT ck_v5_balance_ledger_comment
                CHECK (kind <> 'adjustment' OR trim(coalesce(comment, '')) <> ''),
            CONSTRAINT ck_v5_balance_ledger_ref CHECK (
                kind NOT IN ('refund', 'reversal', 'dispute_won', 'adjustment')
                OR coalesce(ref, '') <> ''
            )
        )
        """
    )
    # A repeated event writes nothing: NULL ref compares as '' (spec 3.3 balance_ledger).
    op.execute(
        "CREATE UNIQUE INDEX uq_v5_balance_ledger_event"
        " ON v5_balance_ledger (payment_id, kind, (coalesce(ref, '')))"
        " WHERE payment_id IS NOT NULL"
    )
    # An adjustment has no payment: its request id is its key.
    op.execute(
        "CREATE UNIQUE INDEX uq_v5_balance_ledger_adjustment"
        " ON v5_balance_ledger (account_id, (coalesce(ref, ''))) WHERE kind = 'adjustment'"
    )
    op.execute(
        "CREATE INDEX ix_v5_balance_ledger_history"
        " ON v5_balance_ledger (account_id, created_at DESC, id DESC)"
    )
    op.execute(
        """
        CREATE TABLE v5_payment_refund_events (
            id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            payment_id varchar(64) NOT NULL REFERENCES v5_orders (id),
            kind varchar(16) NOT NULL,
            ref text NOT NULL,
            amount_kop bigint NOT NULL,
            reversed_kop bigint NOT NULL,
            shortfall_kop bigint NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_v5_payment_refund_events_ref UNIQUE (payment_id, ref),
            CONSTRAINT ck_v5_payment_refund_events_kind
                CHECK (kind IN ('refund', 'dispute', 'dispute_won')),
            CONSTRAINT ck_v5_payment_refund_events_amounts CHECK (
                ref <> '' AND amount_kop > 0 AND reversed_kop >= 0 AND shortfall_kop >= 0
                AND reversed_kop + shortfall_kop <= amount_kop
            )
        )
        """
    )
    op.execute(
        """
        CREATE TABLE v5_withdrawal_requests (
            id varchar(64) PRIMARY KEY,
            account_id bigint NOT NULL REFERENCES v5_accounts (id),
            request_key varchar(128) NOT NULL,
            method varchar(16) NOT NULL,
            details_enc bytea NOT NULL,
            details_hint text NOT NULL,
            amount_kop bigint NOT NULL,
            status varchar(16) NOT NULL,
            flags json NOT NULL,
            reason text,
            decided_by varchar(64),
            decided_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_v5_withdrawal_requests_key UNIQUE (account_id, request_key),
            CONSTRAINT ck_v5_withdrawal_requests_method
                CHECK (method IN ('sbp', 'card', 'usdt_trc20', 'ton')),
            CONSTRAINT ck_v5_withdrawal_requests_amount CHECK (amount_kop > 0),
            CONSTRAINT ck_v5_withdrawal_requests_status
                CHECK (status IN ('pending', 'paid', 'rejected', 'cancelled'))
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_v5_withdrawal_requests_pending"
        " ON v5_withdrawal_requests (account_id) WHERE status = 'pending'"
    )
    op.execute("CREATE INDEX ix_v5_withdrawal_requests_status ON v5_withdrawal_requests (status, created_at)")
    op.execute(
        """
        CREATE TABLE v5_referral_ledger (
            id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            account_id bigint NOT NULL REFERENCES v5_accounts (id),
            kind varchar(16) NOT NULL,
            amount_kop bigint NOT NULL,
            level smallint,
            payment_id varchar(64) REFERENCES v5_orders (id),
            withdrawal_id varchar(64) REFERENCES v5_withdrawal_requests (id),
            ref text,
            comment text,
            created_by varchar(64),
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT ck_v5_referral_ledger_kind CHECK (
                (kind IN ('reward', 'restore', 'release') AND amount_kop > 0)
                OR (kind IN ('reversal', 'hold') AND amount_kop < 0)
            ),
            CONSTRAINT ck_v5_referral_ledger_fields CHECK (
                (kind IN ('reward', 'reversal', 'restore') AND level BETWEEN 1 AND 3
                 AND payment_id IS NOT NULL AND withdrawal_id IS NULL)
                OR (kind IN ('hold', 'release') AND withdrawal_id IS NOT NULL
                    AND payment_id IS NULL AND level IS NULL)
            ),
            CONSTRAINT ck_v5_referral_ledger_ref CHECK (
                (kind IN ('reversal', 'restore') AND coalesce(ref, '') <> '')
                OR (kind NOT IN ('reversal', 'restore') AND ref IS NULL)
            )
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_v5_referral_ledger_payment ON v5_referral_ledger"
        " (payment_id, kind, account_id, (coalesce(level, 0)), (coalesce(ref, '')))"
        " WHERE payment_id IS NOT NULL"
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_v5_referral_ledger_withdrawal ON v5_referral_ledger"
        " (withdrawal_id, kind) WHERE withdrawal_id IS NOT NULL"
    )
    op.execute("CREATE INDEX ix_v5_referral_ledger_account ON v5_referral_ledger (account_id, id DESC)")
    op.execute(
        """
        CREATE TABLE v5_payout_details (
            id varchar(64) PRIMARY KEY,
            account_id bigint NOT NULL REFERENCES v5_accounts (id),
            method varchar(16) NOT NULL,
            details_enc bytea NOT NULL,
            details_hint text NOT NULL,
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT uq_v5_payout_details_method UNIQUE (account_id, method),
            CONSTRAINT ck_v5_payout_details_method
                CHECK (method IN ('sbp', 'card', 'usdt_trc20', 'ton'))
        )
        """
    )


def _transfer(bind, rows) -> bool:
    """Moves each positive RUB credit into the main balance; True if any money moved."""
    moved = False
    for account_id, balance, _reserved, currency in rows:
        if balance <= 0:
            continue
        credit = Decimal(balance)
        amount_kop = int(credit * 100)
        inserted = bind.execute(
            sa.text(
                "INSERT INTO v5_balance_ledger (account_id, kind, amount_kop, ref, comment)"
                " VALUES (:account, 'adjustment', :amount, :ref, :comment)"
                " ON CONFLICT DO NOTHING RETURNING id"
            ),
            {
                "account": account_id,
                "amount": amount_kop,
                "ref": TRANSFER_REF,
                "comment": TRANSFER_COMMENT,
            },
        ).scalar()
        if inserted is None:
            continue
        bind.execute(
            sa.text(
                "UPDATE v5_accounts SET balance_kop = balance_kop + :amount,"
                " credit_balance = credit_balance - :credit WHERE id = :account"
            ),
            {"account": account_id, "amount": amount_kop, "credit": credit},
        )
        bind.execute(
            sa.text(
                "INSERT INTO v5_credit_ledger"
                " (id, account_id, original_account_id, operation, amount, currency,"
                " provenance, created_at)"
                " VALUES (:id, :account, :account, :operation, :amount, :currency,"
                " 'balance_transfer', now())"
                " ON CONFLICT (operation) DO NOTHING"
            ),
            {
                "id": str(uuid4()),
                "account": account_id,
                "operation": f"balance_transfer:{account_id}",
                "amount": -credit,
                "currency": currency,
            },
        )
        moved = True
    return moved


def upgrade():
    bind = op.get_bind()
    rows = _credits(bind)
    _check(rows)
    _schema()
    if _transfer(bind, rows):
        bind.execute(
            sa.text(
                "INSERT INTO v5_settings (key, value) VALUES (:key, CAST(:value AS json))"
                " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ),
            {"key": BALANCE_SETTING, "value": '{"value": "true"}'},
        )


def downgrade():
    raise RuntimeError("Подтверждённые денежные записи нельзя удалять откатом.")
