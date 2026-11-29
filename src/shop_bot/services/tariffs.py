"""Shared tariff editing for Telegram and the web panel."""

import asyncio
import json
from uuid import UUID

from shop_bot.core.exceptions import ServiceError
from shop_bot.db import catalog
from shop_bot.services.subscriptions.runtime import remote_client

FIELDS = (
    ("plan_name", "Название", "Введите название тарифа (до 100 символов)."),
    ("months", "Срок, мес.", "Введите срок в месяцах: от 1 до 120."),
    ("price", "Цена, RUB", "Введите цену в RUB, например 199.00."),
    ("traffic_limit_bytes", "Трафик, байт", "Введите лимит трафика в байтах. 0 — без лимита."),
    ("device_limit", "Устройства", "Введите лимит устройств. 0 — без лимита."),
    ("internal_squads", "Сквады", "Выберите сквады кнопками или введите их UUID через запятую."),
)
DEFAULTS = dict(
    plan_name="Тариф",
    months="1",
    price="199",
    traffic_limit_bytes="0",
    device_limit="0",
    internal_squads="11111111-1111-4111-8111-111111111111",
)


def validate_field(name, value):
    if name not in DEFAULTS or not isinstance(value, str):
        raise ServiceError("Отправьте значение текстом.")
    catalog.validate_plan(DEFAULTS | {name: value})
    return value.strip()


def get_draft(plan_id):
    plan = catalog.get_plan_by_id(plan_id)
    if not plan:
        raise ServiceError("Тариф не найден.")
    try:
        squads = json.loads(plan["internal_squads"])
        if not isinstance(squads, list):
            raise ValueError
        squad_text = ",".join(str(UUID(s)) for s in squads)
    except (ValueError, TypeError, AttributeError):
        squad_text = ""
    return {key: str(plan[key]) for key in DEFAULTS} | {
        "internal_squads": squad_text,
        "plan_id": plan_id,
    }


def save(data, *, request_key):
    if not request_key or len(request_key) > 100:
        raise ServiceError("Откройте форму тарифа заново.")
    return catalog.save_plan(data, request_key=request_key)


async def squads():
    try:
        async with asyncio.timeout(8), remote_client() as client:
            items = await client.squads()
        return [
            {"uuid": str(UUID(item["uuid"])), "name": str(item["name"])[:80]} for item in items
        ][:100]
    except TimeoutError:
        raise ServiceError("Список сквадов временно недоступен. Укажите UUID вручную.") from None
    except (KeyError, ValueError, TypeError):
        raise ServiceError("Remnawave вернул некорректный список сквадов.") from None
