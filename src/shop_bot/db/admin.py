"""Bounded read models for both administration interfaces."""

from shop_bot.core.money import rub, user_money
from shop_bot.db.session import connect
from shop_bot.port.context import current


def statistics():
    if runtime := current():
        return runtime.web.statistics()
    with connect() as conn:
        users = conn.execute(
            "SELECT count(*),coalesce(sum(total_spent_minor),0) FROM users"
        ).fetchone()
        counts = dict(conn.execute("SELECT status,count(*) FROM payments GROUP BY status"))
        return dict(
            users=users[0],
            revenue=rub(users[1]),
            subscriptions=conn.execute("SELECT count(*) FROM subscriptions").fetchone()[0],
            plans=conn.execute("SELECT count(*) FROM plans WHERE enabled=1").fetchone()[0],
            paid=counts.get("paid", 0) + counts.get("provisioning", 0),
            fulfilled=counts.get("fulfilled", 0),
            review=conn.execute("SELECT count(*) FROM payments WHERE review_required=1").fetchone()[
                0
            ],
        )


def referrals(page=1):
    if runtime := current():
        return runtime.web.referrals(page)
    with connect() as conn:
        return [
            dict(r, reward=rub(r["referral_balance_all_minor"]))
            for r in conn.execute(
                "SELECT u.telegram_id,u.username,u.referral_balance_all_minor,count(r.id) AS invited "
                "FROM users u LEFT JOIN users r ON r.referred_by=u.telegram_id "
                "GROUP BY u.id HAVING count(r.id)>0 "
                "ORDER BY u.referral_balance_all_minor DESC,u.telegram_id LIMIT 20 OFFSET ?",
                ((max(1, page) - 1) * 20,),
            )
        ]


def find_users(query):
    if runtime := current():
        return runtime.web.users(query)
    query = query.strip()[:100]
    if not query:
        return []
    with connect() as conn:
        return [
            user_money(r)
            for r in conn.execute(
                "SELECT * FROM users WHERE CAST(id AS TEXT)=? OR CAST(telegram_id AS TEXT)=? "
                "OR lower(username)=lower(?) ORDER BY id LIMIT 20",
                (query, query, query.lstrip("@")),
            )
        ]
