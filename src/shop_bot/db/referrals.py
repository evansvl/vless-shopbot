from shop_bot.core.exceptions import ServiceError
from shop_bot.core.money import minor_units, rub
from shop_bot.db.session import connect


def request_withdrawal(telegram_id, details, minimum):
    with connect(immediate=True) as conn:
        user = conn.execute("SELECT * FROM users WHERE telegram_id=?", (telegram_id,)).fetchone()
        if not user or user["referral_balance_minor"] < minor_units(minimum):
            raise ServiceError("Ваш баланс недостаточен для вывода.")
        if conn.execute(
            "SELECT 1 FROM withdrawals WHERE telegram_id=? AND status='pending'", (telegram_id,)
        ).fetchone():
            raise ServiceError("Ваша заявка уже ожидает рассмотрения.")
        conn.execute(
            "INSERT INTO withdrawals(telegram_id,amount,amount_minor,details) VALUES (?,?,?,?)",
            (
                telegram_id,
                str(rub(user["referral_balance_minor"])),
                user["referral_balance_minor"],
                details,
            ),
        )
        return rub(user["referral_balance_minor"])


def resolve_withdrawal(telegram_id, approve):
    with connect(immediate=True) as conn:
        request = conn.execute(
            "SELECT * FROM withdrawals WHERE telegram_id=? AND status='pending'", (telegram_id,)
        ).fetchone()
        if not request:
            raise ServiceError("Нет ожидающей заявки на вывод.")
        if approve:
            balance = conn.execute(
                "SELECT referral_balance_minor FROM users WHERE telegram_id=?", (telegram_id,)
            ).fetchone()[0]
            remaining = balance - request["amount_minor"]
            changed = conn.execute(
                "UPDATE users SET referral_balance_minor=?,referral_balance=? WHERE telegram_id=? AND referral_balance_minor>=?",
                (remaining, str(rub(remaining)), telegram_id, request["amount_minor"]),
            ).rowcount
            if not changed:
                raise ServiceError("Недостаточно средств на балансе.")
        conn.execute(
            "UPDATE withdrawals SET status=? WHERE id=?",
            ("approved" if approve else "declined", request["id"]),
        )
        return rub(request["amount_minor"])
