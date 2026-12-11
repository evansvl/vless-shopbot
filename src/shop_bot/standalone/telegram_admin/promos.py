"""Promo codes in the Telegram admin (row 3.7, commit 10) [M], from the shipap bot.

the shipap bot's `promo_admin.py` (`PromoAdminFlow`): the list, a promo card, delete with a
confirmation, and the creation steps: code, reward kind, value, product (free days), audience,
total limit, review, save. `promo_reward` and `percent` are from the shipap bot's `adapter.py`.

The draft is no longer a process-memory `Draft` with a revision: the typed values are the
conversation's awaited input, the chosen ones the data of the next buttons, all in this user's
Redis state. The backend (`Admin.bot_promos`, `save_bot_promo`, `delete_bot_promo`) checks
only that the actor is an admin, so every call is preceded by `authorize_admin(actor,
"promos_write")` on the server (`AdminHost.call_checked`).

Unlike the old bot, the admin only creates: `Admin.create_bot_promo` refuses a code that exists
in one transaction under the promo write lock, so neither another admin nor the web panel loses
its terms; the reviewed draft's key makes a second press return the first result.
"""

from __future__ import annotations

import re
import secrets
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from vless_shopbot_core.conversations import Action, Expecting, OnAction
from vless_shopbot_core.middleware import UpdateContext

from . import texts
from .host import AdminHost
from .render import bounded, esc, field

PROMOS, DETAIL, DELETE, DELETE_CONFIRM = (
    "adm.promos",
    "adm.promo",
    "adm.promo.del",
    "adm.promo.del.ok",
)
CREATE, KIND, PRODUCT, AUDIENCE, INFINITY, SAVE = (
    "adm.promo.new",
    "adm.promo.kind",
    "adm.promo.product",
    "adm.promo.aud",
    "adm.promo.inf",
    "adm.promo.save",
)
CODE_INPUT, VALUE_INPUT, LIMIT_INPUT = "adm.promo.code", "adm.promo.value", "adm.promo.limit"
CAPABILITY = "promos_write"
PAGE_SIZE = 5
KINDS = {
    "percent": ("Скидка в процентах", "Введите процент скидки: больше 0, не больше 100."),
    "fixed_rub": ("Скидка в рублях", "Введите сумму скидки в рублях."),
    "free_days": ("Бесплатные дни", "Введите количество бесплатных дней."),
}
AUDIENCES = {
    "all": ("Все клиенты", "Все клиенты"),
    "first_purchase": ("Только новые", "Только новые клиенты"),
    "renewal": ("При продлении", "Продление"),
}
CODE = re.compile(r"[A-Z0-9_-]{1,40}")
NUMBER = re.compile(r"[0-9]{1,8}(?:[.,][0-9]{1,2})?", re.ASCII)
"""An owner's amount: ASCII digits, one separator, at most two decimals, no exponent."""
LIMIT = re.compile(r"[0-9]{1,10}", re.ASCII)
MAX_AMOUNT = Decimal("99999999.99")
MAX_DAYS = 3650
MAX_LIMIT = 2_147_483_647
VALUE_ERROR = "Проверьте значение: положительная сумма или число дней; скидка до 100%."


def percent(value: object) -> str:
    number = bounded(value)
    if number is None:
        return "Не настроено"
    # Two decimals at most, as the owner types them: a long stored value stays short.
    return (
        format(number.quantize(Decimal("0.01"), ROUND_HALF_UP).normalize(), "f").replace(".", ",")
        + "%"
    )


def rub(value: object) -> str:
    number = bounded(value)
    if number is None:
        return "Неизвестно"
    return f"{number:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def promo_reward(promo: dict[str, Any]) -> str:
    kind = promo.get("reward_type", "percent")
    if kind == "fixed_rub":
        return "Скидка " + rub(promo.get("amount_rub"))
    if kind == "free_days":
        return f"Бесплатный доступ: {promo.get('reward_days', '-')} дней"
    return "Скидка " + percent(promo.get("percent"))


def parse_code(text: str) -> str:
    code = text.strip().upper()
    if not CODE.fullmatch(code):
        raise ValueError("Код: 1-40 латинских букв, цифр, дефисов или подчёркиваний.")
    return code


def parse_reward(kind: str, text: str) -> dict[str, Any]:
    """The reward fields of one kind from the owner's text; `ValueError` for anything else.

    Never negative, zero, NaN or infinite; a percent at most 100, rubles at most 99 999 999,99
    with kopecks, days a whole number up to 3650 (the limits of `promos.validate_promo`).
    """
    text = text.strip()
    if not NUMBER.fullmatch(text):  # before `Decimal`: no exponent, no huge strings
        raise ValueError(VALUE_ERROR)
    value = Decimal(text.replace(",", "."))
    if value <= 0:
        raise ValueError(VALUE_ERROR)
    if kind == "percent" and value <= 100:
        return {"percent": format(value, "f")}
    if kind == "fixed_rub" and value <= MAX_AMOUNT and value == value.quantize(Decimal("0.01")):
        return {"amount_rub": format(value.quantize(Decimal("0.01")), "f")}
    if kind == "free_days" and value == value.to_integral_value() and value <= MAX_DAYS:
        return {"reward_days": int(value)}
    raise ValueError(VALUE_ERROR)


def parse_limit(text: str) -> int:
    text = text.strip()
    if not LIMIT.fullmatch(text) or not 1 <= int(text) <= MAX_LIMIT:
        raise ValueError("Введите положительное целое число активаций или выберите «Без лимита».")
    return int(text)


def _limit(value: object) -> str:
    return "без лимита" if value is None else str(value)


def _page(action: Action) -> int:
    """The list page in the button's data: 1 to 1000, anything else is the first page."""
    page = action.data.get("page", 1)
    return page if type(page) is int and 1 <= page <= 1000 else 1


def register(router: Router, console: Any, admin: Any) -> None:
    async def allowed(host: AdminHost, *, keep_input: bool = False) -> bool:
        if not keep_input:
            host.ctx.conversation.finish()
        if admin is not None and await host.allowed(CAPABILITY):
            return True
        await host.unavailable()
        return False

    async def call(host: AdminHost, method: str, *args: Any) -> Any:
        return await host.call_checked(admin, CAPABILITY, method, *args)

    async def stale(host: AdminHost) -> None:
        await host.show(
            "admin_promos",
            "Промокоды",
            [esc("Черновик устарел. Создайте промокод заново.")],
            [[host.button("Создать промокод", CREATE, icon="admin_promo_create")]],
        )

    async def promos(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host):
            return
        items = list(await call(host, "bot_promos"))
        page = _page(action)
        visible = items[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
        rows = [[host.button("Создать промокод", CREATE, icon="admin_promo_create")]]
        rows += [
            [
                host.button(
                    f"{item['code']} ({promo_reward(item)}) "
                    f"({item.get('redeemed_count', 0)}/{_limit(item.get('total_limit'))})",
                    DETAIL,
                    icon="admin_promos",
                    code=item["code"],
                    page=page,
                )
            ]
            for item in visible
        ]
        nav = []
        if page > 1:
            nav.append(host.button(texts.PREVIOUS, PROMOS, icon="prev", page=page - 1))
        if page * PAGE_SIZE < len(items):
            nav.append(host.button(texts.NEXT, PROMOS, icon="next", page=page + 1))
        body = [esc("Выберите промокод." if visible else "Промокодов пока нет.")]
        await host.show("admin_promos", "Промокоды", body, [*rows, nav])

    async def found(host: AdminHost, action: Action) -> dict[str, Any] | None:
        code = action.data.get("code")
        items = await call(host, "bot_promos")
        promo = next((item for item in items if item.get("code") == code), None)
        if promo is None:
            await host.show(
                "admin_promos",
                "Промокоды",
                [esc("Промокод не найден. Обновите список.")],
                [[host.button("Промокоды", PROMOS, icon="admin_promos")]],
            )
        return promo

    async def detail(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host) or (promo := await found(host, action)) is None:
            return
        body = [
            esc(f"{promo['code']} · {promo_reward(promo)}"),
            esc("Включён" if promo.get("enabled") else "Выключен"),
            esc(
                f"Активировали: {promo.get('activated_users', 0)} чел. · "
                f"Использовано: {promo.get('redeemed_count', 0)}"
            ),
            esc(
                f"Общий лимит: {_limit(promo.get('total_limit'))} · "
                f"Осталось: {_limit(promo.get('remaining_uses'))}"
            ),
            field("На аккаунт", promo.get("per_account_limit", 1)),
        ]
        if promo.get("reserved_count"):
            body.append(
                esc(
                    f"Резервы неоплаченных заказов: {promo['reserved_count']}. Они учитываются "
                    "в остатке, но не в использованных."
                )
            )
        if promo.get("historical_usage_unknown"):
            body.append(
                esc(
                    "Старые данные неполные: показаны подтверждённые активации и использования; "
                    "остаток учитывает исторические резервы."
                )
            )
        page = _page(action)
        delete = host.button(
            "Удалить промокод",
            DELETE,
            icon="admin_promo_confirm",
            style="danger",
            code=promo["code"],
            page=page,
        )
        # «Назад» to the list page the card was opened from (plan 10.16, Б5).
        await host.show(
            "admin_promos", "Промокоды", body, [[delete]], back=PROMOS, back_data={"page": page}
        )

    async def delete(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host) or (promo := await found(host, action)) is None:
            return
        body = [
            esc(f"Удалить промокод {promo['code']}?"),
            esc(
                "Новые активации прекратятся. История использования и финансовые операции "
                "сохранятся."
            ),
        ]
        confirm = host.button(
            "Удалить промокод",
            DELETE_CONFIRM,
            icon="admin_promo_confirm",
            style="danger",
            code=promo["code"],
        )
        # «Назад» to the card, which keeps its list page (plan 10.16, Б5).
        await host.show(
            "admin_promos",
            "Промокоды",
            body,
            [[confirm]],
            back=DETAIL,
            back_data={"code": promo["code"], "page": _page(action)},
        )

    async def delete_confirm(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        code = action.data.get("code")
        if not await allowed(host):
            return
        if not isinstance(code, str) or not CODE.fullmatch(code):
            await stale(host)
            return
        await call(host, "delete_bot_promo", code, "Удаление промокода " + code + " через Telegram")
        await host.show(
            "admin_promos",
            "Промокоды",
            [esc("Промокод удалён. История использования сохранена.")],
            [[host.button("Промокоды", PROMOS, icon="admin_promos")]],
        )

    # Creation

    async def create(query: CallbackQuery, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host):
            return
        ctx.conversation.expect(CODE_INPUT)
        await host.show(
            "admin_promos", "Промокоды", [esc("Отправьте код нового промокода одним сообщением.")]
        )

    async def kinds(host: AdminHost, values: dict[str, Any]) -> None:
        rows = [
            [host.button(label, KIND, icon=f"admin_promo_{kind}", values=values, kind=kind)]
            for kind, (label, _) in KINDS.items()
        ]
        await host.show("admin_promos", "Промокоды", [esc("Выберите награду.")], rows)

    async def on_code(message: Message, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        if not await allowed(host, keep_input=True):
            return
        try:
            code = parse_code(message.text or "")
        except ValueError as error:
            await host.show("admin_promos", "Промокоды", [esc(error)])
            return
        if any(item.get("code") == code for item in await call(host, "bot_promos")):
            await host.show(
                "admin_promos", "Промокоды", [esc("Такой код уже есть. Отправьте другой код.")]
            )
            return
        ctx.conversation.finish()
        await kinds(host, {"code": code, "enabled": True, "percent": "0", "per_account_limit": 1})

    def values_of(data: Any) -> dict[str, Any] | None:
        values = data.get("values")
        return (
            dict(values)
            if isinstance(values, dict) and isinstance(values.get("code"), str)
            else None
        )

    async def kind(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        values, chosen = values_of(action.data), action.data.get("kind")
        if not await allowed(host):
            return
        if values is None or chosen not in KINDS:
            await stale(host)
            return
        ctx.conversation.expect(VALUE_INPUT, values=values | {"reward_type": chosen})
        await host.show("admin_promos", "Промокоды", [esc(KINDS[chosen][1])])

    async def audiences(host: AdminHost, values: dict[str, Any]) -> None:
        rows = [
            [host.button(label, AUDIENCE, icon=f"admin_promo_{key}", values=values, audience=key)]
            for key, (label, _) in AUDIENCES.items()
        ]
        await host.show(
            "admin_promos",
            "Промокоды",
            [esc("Кто может использовать код? Каждый аккаунт один раз.")],
            rows,
        )

    async def on_value(message: Message, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        values = values_of(ctx.conversation.draft)
        if not await allowed(host, keep_input=True):
            return
        if values is None or values.get("reward_type") not in KINDS:
            ctx.conversation.finish()
            await stale(host)
            return
        try:
            values |= parse_reward(values["reward_type"], message.text or "")
        except ValueError as error:
            await host.show("admin_promos", "Промокоды", [esc(error)])
            return
        ctx.conversation.finish()
        if values["reward_type"] != "free_days":
            await audiences(host, values)
            return
        products = await host.call("bot_products")
        rows = [
            [
                host.button(
                    str(item.get("name") or item["id"])[:60],
                    PRODUCT,
                    icon="subscription",
                    values=values,
                    product=str(item["id"]),
                )
            ]
            for item in products.get("items") or []
            if item.get("available")
        ]
        body = [
            esc(
                "Выберите тариф для новой подписки. Если у клиента уже есть подписка, "
                "сохраняется её тариф."
            )
        ]
        await host.show("admin_promos", "Промокоды", body, rows)

    async def product(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        values, chosen = values_of(action.data), action.data.get("product")
        if not await allowed(host):
            return
        if values is None or not isinstance(chosen, str):
            await stale(host)
            return
        await audiences(host, values | {"product_id": chosen})

    async def audience(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        values, chosen = values_of(action.data), action.data.get("audience")
        if not await allowed(host):
            return
        if values is None or chosen not in AUDIENCES:
            await stale(host)
            return
        values |= {"audience": chosen}
        ctx.conversation.expect(LIMIT_INPUT, values=values)
        await host.show(
            "admin_promos",
            "Промокоды",
            [
                esc(
                    "Введите общий лимит активаций или выберите «Без лимита». На один аккаунт "
                    "одна активация."
                )
            ],
            [[host.button("Без лимита ♾", INFINITY, values=values)]],
        )

    async def review(host: AdminHost, values: dict[str, Any]) -> None:
        save = host.button(
            "Сохранить промокод",
            SAVE,
            icon="admin_promo_confirm",
            style="success",
            values=values,
            key=secrets.token_urlsafe(16),
        )
        body = [
            field("Код", values["code"]),
            field("Награда", promo_reward(values)),
            field("Кому", AUDIENCES.get(values.get("audience"), ("", "?"))[1]),
            field("Всего активаций", _limit(values.get("total_limit"))),
            esc("Один раз на аккаунт"),
        ]
        await host.show("admin_promos", "Промокоды", body, [[save]])

    async def on_limit(message: Message, ctx: UpdateContext) -> None:
        host = AdminHost(ctx, console)
        values = values_of(ctx.conversation.draft)
        if not await allowed(host, keep_input=True):
            return
        if values is None:
            ctx.conversation.finish()
            await stale(host)
            return
        try:
            values["total_limit"] = parse_limit(message.text or "")
        except ValueError as error:
            infinity = host.button("Без лимита ♾", INFINITY, values=values)
            await host.show("admin_promos", "Промокоды", [esc(error)], [[infinity]])
            return
        ctx.conversation.finish()
        await review(host, values)

    async def infinity(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        values = values_of(action.data)
        if not await allowed(host):
            return
        if values is None or "audience" not in values:
            await stale(host)
            return
        await review(host, values | {"total_limit": None})

    async def save(query: CallbackQuery, ctx: UpdateContext, action: Action) -> None:
        host = AdminHost(ctx, console)
        values, key = values_of(action.data), action.data.get("key")
        if not await allowed(host):
            return
        if (
            values is None
            or "audience" not in values
            or "total_limit" not in values
            or not isinstance(key, str)
        ):
            await stale(host)
            return
        # Create-only and atomic on the server: an existing code, even with the same terms and
        # other dates set in the web panel, is refused; the same press again is the first result.
        await call(
            host,
            "create_bot_promo",
            values,
            "Создание промокода " + values["code"] + " через Telegram",
            "telegram:" + key,
        )
        await host.show(
            "admin_promos",
            "Промокоды",
            [esc("Промокод сохранён. Изменение записано в журнал.")],
            [[host.button("Промокоды", PROMOS, icon="admin_promos")]],
        )

    callback = router.callback_query
    for handler, name in (
        (promos, PROMOS),
        (detail, DETAIL),
        (delete, DELETE),
        (delete_confirm, DELETE_CONFIRM),
        (create, CREATE),
        (kind, KIND),
        (product, PRODUCT),
        (audience, AUDIENCE),
        (infinity, INFINITY),
        (save, SAVE),
    ):
        callback.register(handler, OnAction(name))
    text = (F.text, ~F.text.startswith("/"))
    router.message.register(on_code, Expecting(CODE_INPUT), *text)
    router.message.register(on_value, Expecting(VALUE_INPUT), *text)
    router.message.register(on_limit, Expecting(LIMIT_INPUT), *text)
