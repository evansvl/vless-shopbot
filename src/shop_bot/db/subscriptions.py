from shop_bot.core.exceptions import ServiceError
from shop_bot.db.session import connect
from shop_bot.port.context import current

SELECT = """SELECT s.*,s.id AS key_id,u.telegram_id AS user_id FROM subscriptions s JOIN users u ON u.id=s.local_user_id"""


def get_user_keys(user_id):
    if runtime := current():
        return runtime.web.keys(user_id)
    with connect() as conn:
        return [
            dict(r)
            for r in conn.execute(SELECT + " WHERE u.telegram_id=? ORDER BY s.id", (user_id,))
        ]


def get_key_by_id(key_id):
    with connect() as conn:
        row = conn.execute(SELECT + " WHERE s.id=?", (key_id,)).fetchone()
        return dict(row) if row else None


def get_all_keys():
    with connect() as conn:
        return [dict(r) for r in conn.execute(SELECT)]


def get_total_keys_count():
    if runtime := current():
        return runtime.web.statistics()["subscriptions"]
    with connect() as conn:
        return conn.execute("SELECT count(*) FROM subscriptions").fetchone()[0]


def update_remote_state(key_id, remote):
    with connect() as conn:
        conn.execute(
            "UPDATE subscriptions SET subscription_url=?,expiry_date=?,status=?,short_uuid=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (
                str(remote.subscription_url),
                remote.expire_at.isoformat(),
                remote.status,
                remote.short_uuid,
                key_id,
            ),
        )


def set_disabled(key_id):
    with connect() as conn:
        conn.execute(
            "UPDATE subscriptions SET status='DISABLED',updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (key_id,),
        )


def request_disabled_for_user(telegram_id):
    with connect() as conn:
        conn.execute(
            "UPDATE subscriptions SET desired_status='DISABLED',access_revision=access_revision+1 WHERE local_user_id=(SELECT id FROM users WHERE telegram_id=?) AND remnawave_user_id IS NOT NULL",
            (telegram_id,),
        )


def relink(key_id, remote):
    with connect(immediate=True) as conn:
        if conn.execute(
            "SELECT 1 FROM subscriptions WHERE remnawave_user_id=?", (remote.id,)
        ).fetchone():
            raise ServiceError("Этот пользователь Remnawave уже связан с другой подпиской.")
        changed = conn.execute(
            "UPDATE subscriptions SET remnawave_user_id=?,remote_username=?,subscription_url=?,expiry_date=?,status=?,short_uuid=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND remnawave_user_id IS NULL",
            (
                remote.id,
                remote.username,
                str(remote.subscription_url),
                remote.expire_at.isoformat(),
                remote.status,
                remote.short_uuid,
                key_id,
            ),
        ).rowcount
        if changed != 1:
            raise ServiceError("Подписка уже привязана или не найдена.")
