import json
from decimal import Decimal
from uuid import UUID

from shop_bot.core.exceptions import ServiceError
from shop_bot.core.money import minor_units, rub
from shop_bot.db.session import connect
from shop_bot.port.context import current


def get_plans(*, enabled_only=True):
    if runtime := current():
        return runtime.web.plans(enabled_only)
    with connect() as conn:
        sql = "SELECT * FROM plans" + (" WHERE enabled=1" if enabled_only else "")
        return [
            dict(r, price=rub(r["price_minor"]))
            for r in conn.execute(sql + " ORDER BY months,plan_id")
        ]


def get_plan_by_id(plan_id):
    if runtime := current():
        return runtime.web.get_plan(plan_id)
    with connect() as conn:
        row = conn.execute("SELECT * FROM plans WHERE plan_id=?", (plan_id,)).fetchone()
        return dict(row, price=rub(row["price_minor"])) if row else None


def validate_plan(data):
    try:
        name = data.get("plan_name", "").strip()
        months = int(data["months"])
        price = Decimal(data["price"])
        traffic = int(data.get("traffic_limit_bytes", 0))
        device = int(data.get("device_limit", 0))
        squads = [
            str(UUID(s.strip())) for s in data.get("internal_squads", "").split(",") if s.strip()
        ]
        if (
            not name
            or len(name) > 100
            or not 1 <= months <= 120
            or not price.is_finite()
            or price <= 0
            or price > Decimal("1000000000")
            or price.quantize(Decimal(".01")) <= 0
            or traffic < 0
            or traffic > 2**63 - 1
            or device < 0
            or device > 2**31 - 1
            or not squads
            or len(squads) > 50
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
        raise ServiceError("Проверьте название, срок, цену, лимиты и UUID сквадов тарифа.") from exc
    return name, months, price, traffic, device, squads


def save_plan(data, *, request_key=None):
    if runtime := current():
        return runtime.web.save_plan(data, request_key)
    name, months, price, traffic, device, squads = validate_plan(data)
    with connect(immediate=True) as conn:
        if request_key:
            prior = conn.execute(
                "SELECT plan_id FROM admin_tariff_saves WHERE request_key=?", (request_key,)
            ).fetchone()
            if prior:
                return prior[0]
        values = (
            name,
            months,
            str(price.quantize(Decimal(".01"))),
            traffic,
            device,
            json.dumps(squads),
            minor_units(price),
        )
        if data.get("plan_id"):
            if not conn.execute(
                "SELECT 1 FROM plans WHERE plan_id=?", (int(data["plan_id"]),)
            ).fetchone():
                raise ServiceError("Тариф не найден.")
            conn.execute(
                """UPDATE plans SET plan_name=?,months=?,price=?,traffic_limit_bytes=?,
                device_limit=?,internal_squads=?,price_minor=?,enabled=1 WHERE plan_id=?""",
                (*values, int(data["plan_id"])),
            )
            plan_id = int(data["plan_id"])
        else:
            cursor = conn.execute(
                """INSERT INTO plans(plan_name,months,price,traffic_limit_bytes,device_limit,
                internal_squads,price_minor,enabled) VALUES (?,?,?,?,?,?,?,1)""",
                values,
            )
            plan_id = cursor.lastrowid
        if request_key:
            conn.execute("INSERT INTO admin_tariff_saves VALUES (?,?)", (request_key, plan_id))
        return plan_id


def delete_plan(plan_id):
    # Historical subscriptions and paid orders keep their plan relationships.
    if runtime := current():
        return runtime.web.disable_plan(plan_id)
    with connect() as conn:
        conn.execute("UPDATE plans SET enabled=0 WHERE plan_id=?", (plan_id,))
