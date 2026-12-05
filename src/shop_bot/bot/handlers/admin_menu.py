"""Admin hub and read-only management screens."""

from html import escape

from aiogram import F, Router, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext

from shop_bot.bot import admin_keyboards as kb
from shop_bot.bot.common import is_admin
from shop_bot.bot.states import AdminLookup
from shop_bot.bot.storage import transition
from shop_bot.core.asyncio import run_sync
from shop_bot.core.config import get_settings
from shop_bot.core.exceptions import ServiceError
from shop_bot.db import admin as queries
from shop_bot.services import broadcasts


def get_router():
    router = Router()
    router.message.filter(lambda e: is_admin(e.from_user.id) and e.chat.type == "private")
    router.callback_query.filter(
        lambda e: is_admin(e.from_user.id) and e.message and e.message.chat.type == "private"
    )

    @router.message(Command("admin"))
    async def command(message: types.Message, state: FSMContext):
        await state.clear()
        await message.answer(
            "🛠 <b>Админ-панель</b>\n\nVLESS Shop Bot · управление", reply_markup=kb.home()
        )

    @router.callback_query(F.data == "admin:home")
    async def home(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        await state.clear()
        await callback.message.edit_text(
            "🛠 <b>Админ-панель</b>\n\nVLESS Shop Bot · управление", reply_markup=kb.home()
        )

    @router.callback_query(F.data == "admin:stats")
    async def stats(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        await state.clear()
        data = await run_sync(queries.statistics)
        text = (
            f"🛠 <b>Статистика</b>\n\nЗа всё время\nПоступления: {data['revenue']:.2f} RUB\n"
            f"Telegram-пользователей: {data['users']}\nПодписок: {data['subscriptions']}\n"
            f"Активных тарифов: {data['plans']}\n\nИсполненных заказов: {data['fulfilled']}\n"
            f"Оплачено, ожидает выдачи: {data['paid']}\nТребует проверки: {data['review']}"
        )
        await callback.message.edit_text(
            text, reply_markup=kb.keyboard([[("Обновить", "admin:stats")]])
        )

    @router.callback_query(F.data.regexp(r"^admin:referrals:\d+$"))
    async def referrals(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        await state.clear()
        page = min(1000000, max(1, int(callback.data.rsplit(":", 1)[1])))
        rows = await run_sync(queries.referrals, page)
        lines = [
            f"{(page - 1) * 20 + i}. {r['telegram_id']} · {r['reward']:.2f} RUB · {r['invited']} чел."
            for i, r in enumerate(rows, 1)
        ]
        nav = []
        if page > 1:
            nav.append(("Предыдущая", f"admin:referrals:{page - 1}"))
        if len(rows) == 20:
            nav.append(("Следующая", f"admin:referrals:{page + 1}"))
        await callback.message.edit_text(
            "🛠 <b>Топ рефералов</b>\n\n" + ("\n".join(lines) or "Приглашённых пока нет."),
            reply_markup=kb.keyboard([nav] if nav else []),
        )

    @router.callback_query(F.data == "admin:users")
    async def users(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        await transition(state, AdminLookup.query, {})
        await callback.message.edit_text(
            "🛠 <b>Пользователи</b>\n\nВведите внутренний ID, Telegram ID или @username пользователя.",
            reply_markup=kb.keyboard([]),
        )

    @router.message(AdminLookup.query)
    async def lookup(message: types.Message):
        matches = await run_sync(queries.find_users, message.text or "")
        lines = []
        for user in matches:
            lines.append(
                f"ID: {user['id']} · Telegram: {user['telegram_id']}\n"
                f"{escape(user['username'] or 'Без username')}\n"
                f"{'Заблокирован' if user['is_banned'] else 'Активен'} · "
                f"Покупки: {user['total_spent']:.2f} RUB"
            )
        await message.answer(
            "🛠 <b>Пользователи</b>\n\n"
            + ("\n\n".join(lines) or "Пользователь не найден. Попробуйте другой ID или username."),
            reply_markup=kb.keyboard([]),
        )

    @router.callback_query(F.data.regexp(r"^admin:person:\d+$"))
    async def person(callback: types.CallbackQuery):
        await callback.answer()
        user_id = int(callback.data.rsplit(":", 1)[1])
        matches = await run_sync(queries.find_users, str(user_id))
        user = next((u for u in matches if u["telegram_id"] == user_id), None)
        if user is None:
            raise ServiceError("Пользователь не найден.")
        await callback.message.edit_text(
            f"🛠 <b>Пользователь</b>\n\nID: {user['id']} · Telegram: {user_id}\n"
            f"{escape(user['username'] or 'Без username')}\n"
            f"Покупки: {user['total_spent']:.2f} RUB",
            reply_markup=kb.keyboard([]),
        )

    @router.callback_query(F.data == "admin:broadcasts")
    async def campaigns(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        await state.clear()
        campaigns = await run_sync(broadcasts.list_campaigns)
        lines = [
            f"{c['created_at']} · {c['id'][:8]}\nПолучателей: {c['recipients']} · "
            f"Доставлено: {c['sent']} · Ошибок: {c['failed']} · "
            f"Неопределённых: {c['uncertain']} · В очереди: {c['pending']}"
            for c in campaigns[:8]
        ]
        await callback.message.edit_text(
            "🛠 <b>Рассылки</b>\n\n" + ("\n\n".join(lines) or "Рассылок пока нет."),
            reply_markup=kb.keyboard(
                [
                    [("Создать рассылку", "start_broadcast")],
                    [("Обновить результаты", "admin:broadcasts")],
                ]
            ),
        )

    @router.callback_query(F.data == "admin:settings")
    async def settings(callback: types.CallbackQuery):
        await callback.answer()
        url = get_settings().application_url
        text = (
            "🛠 <b>Настройки</b>\n\nНастройки Telegram, Remnawave и платежей доступны в веб-панели."
        )
        if url:
            text += f'\n\n<a href="{escape(str(url).rstrip("/") + "/settings", quote=True)}">Открыть настройки</a>'
        await callback.message.edit_text(
            text, reply_markup=kb.keyboard([]), disable_web_page_preview=True
        )

    @router.callback_query(F.data == "admin:messages")
    async def messages(callback: types.CallbackQuery):
        await callback.answer()
        url = get_settings().application_url
        text = "🛠 <b>Сообщения бота</b>\n\nТексты приветствия, экрана согласия и FAQ можно менять в защищённой веб-панели."
        if url:
            text += f'\n\n<a href="{escape(str(url).rstrip("/") + "/messages", quote=True)}">Открыть сообщения</a>'
        await callback.message.edit_text(
            text, reply_markup=kb.keyboard([]), disable_web_page_preview=True
        )

    return router
