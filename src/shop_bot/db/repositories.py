import json
import logging

from shop_bot.core.money import minor_units, rub, user_money
from shop_bot.db.session import connect
from shop_bot.port.context import current

log = logging.getLogger(__name__)


def register_user_if_not_exists(telegram_id: int, username: str, referrer_id=None):
    with connect(immediate=True) as conn:
        if (
            referrer_id == telegram_id
            or not conn.execute(
                "SELECT 1 FROM users WHERE telegram_id=?", (referrer_id,)
            ).fetchone()
        ):
            referrer_id = None
        conn.execute(
            "INSERT INTO users(telegram_id,username,referred_by) VALUES (?,?,?) ON CONFLICT(telegram_id) DO UPDATE SET username=excluded.username",
            (telegram_id, username, referrer_id),
        )


def set_referral_balance(user_id: int, value):
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE users SET referral_balance=?,referral_balance_minor=? WHERE telegram_id=?",
            (str(rub(minor_units(value))), minor_units(value), user_id),
        )
        conn.commit()


def get_referral_count(user_id: int) -> int:
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM users WHERE referred_by = ?", (user_id,))
        return cursor.fetchone()[0] or 0


def get_user(telegram_id: int):
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,))
        user_data = cursor.fetchone()
        return user_money(user_data)


def set_terms_agreed(telegram_id: int):
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET agreed_to_terms = 1 WHERE telegram_id = ?", (telegram_id,))
        conn.commit()
        log.info(f"User {telegram_id} has agreed to terms.")


def get_user_count() -> int:
    if runtime := current():
        return runtime.web.statistics()["users"]
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM users")
        return cursor.fetchone()[0] or 0


def get_total_spent_sum():
    if runtime := current():
        return runtime.web.statistics()["revenue"]
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT total_spent_minor FROM users")
        return rub(sum(row[0] for row in cursor))


def get_paginated_transactions(page: int = 1, per_page: int = 15) -> tuple[list[dict], int]:
    if runtime := current():
        return runtime.web.transactions(page, per_page)
    offset = (page - 1) * per_page
    transactions = []
    total = 0
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM transactions")
        total = cursor.fetchone()[0]
        query = "SELECT * FROM transactions ORDER BY created_date DESC LIMIT ? OFFSET ?"
        cursor.execute(query, (per_page, offset))
        for row in cursor.fetchall():
            transaction_dict = dict(row)
            transaction_dict["amount_rub"] = rub(row["amount_rub_minor"])
            metadata_str = transaction_dict.get("metadata")
            if metadata_str:
                try:
                    metadata = json.loads(metadata_str)
                    if not isinstance(metadata, dict):
                        raise ValueError
                    transaction_dict["service_name"] = metadata.get("service_name", "N/A")
                    transaction_dict["plan_name"] = metadata.get("plan_name", "N/A")
                except ValueError:
                    transaction_dict["service_name"] = "Error"
                    transaction_dict["plan_name"] = "Error"
            else:
                transaction_dict["service_name"] = "N/A"
                transaction_dict["plan_name"] = "N/A"
            transactions.append(transaction_dict)
    return (transactions, total)


def get_daily_stats_for_charts(days: int = 30) -> dict:
    if runtime := current():
        return runtime.web.charts(days)
    stats = {"users": {}, "keys": {}}
    with connect() as conn:
        cursor = conn.cursor()
        query_users = "\n                SELECT date(registration_date) as day, COUNT(*)\n                FROM users\n                WHERE registration_date >= date('now', ?)\n                GROUP BY day\n                ORDER BY day;\n            "
        cursor.execute(query_users, (f"-{days} days",))
        for row in cursor.fetchall():
            stats["users"][row[0]] = row[1]
        query_keys = "\n                SELECT date(created_date) as day, COUNT(*)\n                FROM subscriptions\n                WHERE created_date >= date('now', ?)\n                GROUP BY day\n                ORDER BY day;\n            "
        cursor.execute(query_keys, (f"-{days} days",))
        for row in cursor.fetchall():
            stats["keys"][row[0]] = row[1]
    return stats


def add_support_thread(user_id: int, thread_id: int):
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO support_threads (user_id, thread_id) VALUES (?, ?)",
            (user_id, thread_id),
        )
        conn.commit()


def get_support_thread_id(user_id: int) -> int | None:
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT thread_id FROM support_threads WHERE user_id = ?", (user_id,))
        result = cursor.fetchone()
        return result[0] if result else None


def get_user_id_by_thread(thread_id: int) -> int | None:
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT user_id FROM support_threads WHERE thread_id = ?", (thread_id,))
        result = cursor.fetchone()
        return result[0] if result else None


def get_latest_transaction(user_id: int) -> dict | None:
    if runtime := current():
        return runtime.web.latest_transaction(user_id)
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM transactions WHERE user_id = ? ORDER BY created_date DESC LIMIT 1",
            (user_id,),
        )
        transaction = cursor.fetchone()
        return (
            dict(transaction, amount_rub=rub(transaction["amount_rub_minor"]))
            if transaction
            else None
        )


def get_all_users() -> list[dict]:
    if runtime := current():
        return runtime.web.users()
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM users ORDER BY registration_date DESC")
        return [user_money(row) for row in cursor.fetchall()]


def ban_user(telegram_id: int):
    if runtime := current():
        return runtime.web.ban(telegram_id, True)
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET is_banned = 1 WHERE telegram_id = ?", (telegram_id,))
        conn.commit()


def unban_user(telegram_id: int):
    if runtime := current():
        return runtime.web.ban(telegram_id, False)
    with connect() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE users SET is_banned = 0 WHERE telegram_id = ?", (telegram_id,))
        conn.commit()
