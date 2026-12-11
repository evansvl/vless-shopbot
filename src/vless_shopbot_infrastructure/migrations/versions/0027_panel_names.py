"""Panel names by spec 5.4 (row 2.5, plan 6.1 and 10.6).

- The bot ID of the installation (`install.telegram.bot_code`, spec 3.3: 6 characters of
  lowercase consonants without y and digits) is generated once and stored where the settings
  map of row 2.1 keeps new install fields: the `v5_settings` row `site:install.telegram.bot_code`
  with `{"value": "<json string>"}`. A fresh install gets it from this revision too. A valid
  stored ID is never changed; only a missing or unreadable one is (re)generated.
- `v5_accounts.rw_name_base`: the panel name base of a customer, computed at the first
  subscription named by the rule, unique where set.
- `v5_subscriptions.rw_username`: the panel username by the rule, unique where set; the
  transfer fields of `rw.user.rename` (spec 5.6): the old user's id, name, `shortUuid`,
  `vlessUuid`, passwords and devices, the step reached and the rest of the snapshot.

Existing names are not touched: every new column starts NULL, the panel bindings
(`panel_production:<id>`) keep the old `shop__…` names until the owner runs the rename.
The subscription number counter comes with `seq` in shop_0028.
"""

import json
import re
import secrets

import sqlalchemy as sa
from alembic import op

revision = "shop_0027"
down_revision = "shop_0026"
branch_labels = None
depends_on = None

BOT_CODE_KEY = "site:install.telegram.bot_code"
ALPHABET = "bcdfghjklmnpqrstvwxz0123456789"
BOT_CODE_RE = re.compile(r"[b-df-hj-np-tv-xz0-9]{6}")
RENAME_STEPS = ("planned", "saved", "revoked", "created", "done", "failed", "skipped")


def stored_code(value):
    """The bot ID in a stored `v5_settings` value, or None when it is missing or unreadable."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict) or not isinstance(value.get("value"), str):
        return None
    try:
        code = json.loads(value["value"])
    except ValueError:
        return None
    return code if isinstance(code, str) and BOT_CODE_RE.fullmatch(code) else None


def _bot_code(bind):
    row = bind.execute(
        sa.text("SELECT value FROM v5_settings WHERE key = :key FOR UPDATE"), {"key": BOT_CODE_KEY}
    ).first()
    if row is not None and stored_code(row[0]) is not None:
        return
    code = "".join(secrets.choice(ALPHABET) for _ in range(6))
    value = json.dumps({"value": json.dumps(code)})
    if row is None:
        bind.execute(
            sa.text("INSERT INTO v5_settings (key, value) VALUES (:key, CAST(:value AS json))"),
            {"key": BOT_CODE_KEY, "value": value},
        )
    else:
        bind.execute(
            sa.text("UPDATE v5_settings SET value = CAST(:value AS json) WHERE key = :key"),
            {"key": BOT_CODE_KEY, "value": value},
        )


def upgrade():
    op.execute("ALTER TABLE v5_accounts ADD COLUMN rw_name_base text")
    op.execute(
        "CREATE UNIQUE INDEX uq_v5_accounts_rw_name_base ON v5_accounts (rw_name_base)"
        " WHERE rw_name_base IS NOT NULL"
    )
    steps = ", ".join(f"'{step}'" for step in RENAME_STEPS)
    op.execute(
        f"""
        ALTER TABLE v5_subscriptions
            ADD COLUMN rw_username text,
            ADD COLUMN rw_rename_step varchar(16),
            ADD COLUMN rw_old_user_id bigint,
            ADD COLUMN rw_old_username text,
            ADD COLUMN rw_old_short_uuid text,
            ADD COLUMN rw_old_vless_uuid text,
            ADD COLUMN rw_old_trojan_password text,
            ADD COLUMN rw_old_ss_password text,
            ADD COLUMN rw_old_devices jsonb,
            ADD COLUMN rw_rename jsonb,
            ADD CONSTRAINT ck_v5_subscriptions_rw_rename_step
                CHECK (rw_rename_step IS NULL OR rw_rename_step IN ({steps}))
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_v5_subscriptions_rw_username ON v5_subscriptions (rw_username)"
        " WHERE rw_username IS NOT NULL"
    )
    _bot_code(op.get_bind())


def downgrade():
    op.execute("DROP INDEX IF EXISTS uq_v5_subscriptions_rw_username")
    op.execute(
        """
        ALTER TABLE v5_subscriptions
            DROP CONSTRAINT IF EXISTS ck_v5_subscriptions_rw_rename_step,
            DROP COLUMN IF EXISTS rw_rename,
            DROP COLUMN IF EXISTS rw_old_devices,
            DROP COLUMN IF EXISTS rw_old_ss_password,
            DROP COLUMN IF EXISTS rw_old_trojan_password,
            DROP COLUMN IF EXISTS rw_old_vless_uuid,
            DROP COLUMN IF EXISTS rw_old_short_uuid,
            DROP COLUMN IF EXISTS rw_old_username,
            DROP COLUMN IF EXISTS rw_old_user_id,
            DROP COLUMN IF EXISTS rw_rename_step,
            DROP COLUMN IF EXISTS rw_username
        """
    )
    op.execute("DROP INDEX IF EXISTS uq_v5_accounts_rw_name_base")
    op.execute("ALTER TABLE v5_accounts DROP COLUMN IF EXISTS rw_name_base")
    # The bot ID stays: names in the panel may already depend on it.
