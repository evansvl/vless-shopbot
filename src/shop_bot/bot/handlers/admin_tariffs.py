"""Persistent, admin-only tariff editor; both surfaces use services.tariffs."""

import logging
from html import escape
from uuid import uuid4

from aiogram import F, Router, types
from aiogram.fsm.context import FSMContext

from shop_bot.bot import admin_keyboards as kb
from shop_bot.bot.common import is_admin
from shop_bot.bot.states import TariffEditor
from shop_bot.bot.storage import transition
from shop_bot.core.asyncio import run_sync
from shop_bot.core.exceptions import ServiceError
from shop_bot.db import catalog
from shop_bot.integrations.remnawave.exceptions import RemnawaveError
from shop_bot.services import tariffs

log = logging.getLogger(__name__)


def summary(draft):
    return "\n".join(
        f"<b>{escape(label)}:</b> {escape(str(draft.get(key, '—')))}"
        for key, label, _ in tariffs.FIELDS
    )


async def show_step(message, state, *, edit=True):
    data = await state.get_data()
    step = data["tariff_step"]
    if step == len(tariffs.FIELDS):
        text = "🛠 <b>Проверьте тариф</b>\n\n" + summary(data["tariff_draft"])
        markup = kb.keyboard(
            [
                [("Сохранить тариф", f"admin:tariff:save:{data['tariff_request_key']}")],
                [("Изменить поля", "admin:tariff:restart")],
            ],
            back="admin:tariffs:1",
        )
    else:
        key, label, prompt = tariffs.FIELDS[step]
        text = f"🛠 <b>Тариф · {escape(label)}</b>\n\n{prompt}"
        current = data["tariff_draft"].get(key)
        if current is not None:
            text += f"\n\nСейчас: {escape(str(current))}"
        rows = []
        if current is not None and str(current):
            rows.append([("Оставить текущее", "admin:tariff:keep")])
        if key == "internal_squads":
            choices = data.get("tariff_squads", [])
            selected = data.get("tariff_selected", [])
            for index, squad in enumerate(choices):
                rows.append(
                    [
                        (
                            ("✓ " if squad["uuid"] in selected else "") + squad["name"],
                            f"admin:squad:{index}",
                        )
                    ]
                )
            if selected:
                rows.append([("Подтвердить сквады", "admin:tariff:squads_done")])
        rows.append([("Предыдущее поле", "admin:tariff:previous")])
        markup = kb.keyboard(rows, back="admin:tariffs:1")
    if edit:
        await message.edit_text(text, reply_markup=markup)
    else:
        await message.answer(text, reply_markup=markup)


async def advance(message, state, value, *, edit=True):
    data = await state.get_data()
    step = data["tariff_step"]
    key = tariffs.FIELDS[step][0]
    value = tariffs.validate_field(key, value)
    draft = data["tariff_draft"] | {key: value}
    next_step = step + 1
    changes = {"tariff_draft": draft, "tariff_step": next_step}
    if next_step == len(tariffs.FIELDS) - 1:
        try:
            changes["tariff_squads"] = (await tariffs.squads())[:20]
        except (RemnawaveError, ServiceError):
            log.warning("operation=tariff_squads unavailable=true")
            changes["tariff_squads"] = []
    await transition(
        state,
        TariffEditor.confirm if next_step == len(tariffs.FIELDS) else TariffEditor.field,
        data | changes,
    )
    await show_step(message, state, edit=edit)


def get_router():
    router = Router()
    router.message.filter(lambda e: is_admin(e.from_user.id) and e.chat.type == "private")
    router.callback_query.filter(
        lambda e: is_admin(e.from_user.id) and e.message and e.message.chat.type == "private"
    )

    @router.callback_query(F.data.regexp(r"^admin:tariffs:\d+$"))
    async def listing(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        await state.clear()
        plans = await run_sync(catalog.get_plans, enabled_only=False)
        page = min(max(1, int(callback.data.rsplit(":", 1)[1])), max(1, (len(plans) + 7) // 8))
        rows = [[("Добавить тариф", "admin:tariff:new")]]
        rows += [
            [
                (
                    f"{'✓' if p['enabled'] else '⏸'} {p['plan_name']}",
                    f"admin:tariff:view:{p['plan_id']}",
                )
            ]
            for p in plans[(page - 1) * 8 : page * 8]
        ]
        nav = []
        if page > 1:
            nav.append(("Предыдущая", f"admin:tariffs:{page - 1}"))
        if page * 8 < len(plans):
            nav.append(("Следующая", f"admin:tariffs:{page + 1}"))
        if nav:
            rows.append(nav)
        await callback.message.edit_text(
            "🛠 <b>Тарифы</b>\n\n" + ("Выберите тариф." if plans else "Тарифов пока нет."),
            reply_markup=kb.keyboard(rows),
        )

    @router.callback_query(F.data.regexp(r"^admin:tariff:view:\d+$"))
    async def view(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        await state.clear()
        plan_id = int(callback.data.rsplit(":", 1)[1])
        draft = await run_sync(tariffs.get_draft, plan_id)
        plan = await run_sync(catalog.get_plan_by_id, plan_id)
        rows = [[("Изменить тариф", f"admin:tariff:edit:{plan_id}")]]
        if plan["enabled"]:
            rows.append([("Отключить тариф", f"admin:tariff:disable:{plan_id}")])
        await callback.message.edit_text(
            "🛠 <b>Тариф</b>\n\n"
            + summary(draft)
            + ("\n\nАктивен" if plan["enabled"] else "\n\nОтключён"),
            reply_markup=kb.keyboard(rows, back="admin:tariffs:1"),
        )

    @router.callback_query(F.data == "admin:tariff:new")
    @router.callback_query(F.data.regexp(r"^admin:tariff:edit:\d+$"))
    async def begin(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        draft = (
            {}
            if callback.data.endswith(":new")
            else await run_sync(tariffs.get_draft, int(callback.data.rsplit(":", 1)[1]))
        )
        await transition(
            state,
            TariffEditor.field,
            {"tariff_draft": draft, "tariff_step": 0, "tariff_request_key": str(uuid4())},
        )
        await show_step(callback.message, state)

    @router.message(TariffEditor.field)
    async def field(message: types.Message, state: FSMContext):
        try:
            await advance(message, state, message.text, edit=False)
        except ServiceError as exc:
            await message.answer(str(exc), reply_markup=kb.keyboard([], back="admin:tariffs:1"))

    @router.callback_query(TariffEditor.field, F.data == "admin:tariff:keep")
    async def keep(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        data = await state.get_data()
        await advance(
            callback.message,
            state,
            str(data["tariff_draft"].get(tariffs.FIELDS[data["tariff_step"]][0], "")),
        )

    @router.callback_query(TariffEditor.field, F.data.regexp(r"^admin:squad:\d+$"))
    async def squad(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        data = await state.get_data()
        index = int(callback.data.rsplit(":", 1)[1])
        choices = data.get("tariff_squads", [])
        if data["tariff_step"] != 5 or index >= len(choices):
            raise ServiceError("Кнопка устарела. Откройте тариф заново.")
        selected = data.get("tariff_selected", [])
        value = choices[index]["uuid"]
        selected = [s for s in selected if s != value] if value in selected else selected + [value]
        await state.update_data(tariff_selected=selected)
        await show_step(callback.message, state)

    @router.callback_query(TariffEditor.field, F.data == "admin:tariff:squads_done")
    async def squads_done(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        data = await state.get_data()
        if data["tariff_step"] != 5:
            raise ServiceError("Кнопка устарела.")
        await advance(callback.message, state, ",".join(data.get("tariff_selected", [])))

    @router.callback_query(TariffEditor.field, F.data == "admin:tariff:previous")
    @router.callback_query(TariffEditor.confirm, F.data == "admin:tariff:restart")
    async def previous(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        data = await state.get_data()
        new_step = 0 if callback.data.endswith("restart") else max(0, data["tariff_step"] - 1)
        await transition(state, TariffEditor.field, data | {"tariff_step": new_step})
        await show_step(callback.message, state)

    @router.callback_query(TariffEditor.confirm, F.data.startswith("admin:tariff:save:"))
    async def save(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        data = await state.get_data()
        if callback.data.removeprefix("admin:tariff:save:") != data["tariff_request_key"]:
            raise ServiceError("Кнопка устарела. Проверьте текущий тариф.")
        plan_id = await run_sync(
            tariffs.save, data["tariff_draft"], request_key=data["tariff_request_key"]
        )
        await state.clear()
        await callback.message.edit_text(
            "✅ Тариф сохранён.",
            reply_markup=kb.keyboard(
                [[("Открыть тариф", f"admin:tariff:view:{plan_id}")]], back="admin:tariffs:1"
            ),
        )

    @router.callback_query(F.data.regexp(r"^admin:tariff:disable:\d+$"))
    async def disable_prompt(callback: types.CallbackQuery):
        await callback.answer()
        plan_id = int(callback.data.rsplit(":", 1)[1])
        await run_sync(tariffs.get_draft, plan_id)
        await callback.message.edit_text(
            "Отключить тариф для новых покупок?\nСуществующие подписки сохранятся.",
            reply_markup=kb.keyboard(
                [[("Отключить", f"admin:tariff:off:{plan_id}")]],
                back=f"admin:tariff:view:{plan_id}",
            ),
        )

    @router.callback_query(F.data.regexp(r"^admin:tariff:off:\d+$"))
    async def disable(callback: types.CallbackQuery):
        await callback.answer()
        await run_sync(catalog.delete_plan, int(callback.data.rsplit(":", 1)[1]))
        await callback.message.edit_text(
            "Тариф отключён.", reply_markup=kb.keyboard([], back="admin:tariffs:1")
        )

    return router
