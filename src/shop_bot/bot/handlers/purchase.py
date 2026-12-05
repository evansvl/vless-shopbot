from aiogram import F, Router, types
from aiogram.fsm.context import FSMContext

from shop_bot.bot import keyboards
from shop_bot.bot.common import is_valid_email, registration_required
from shop_bot.bot.states import PaymentProcess
from shop_bot.bot.storage import transition
from shop_bot.bot.texts import CHOOSE_PAYMENT_METHOD_MESSAGE, CHOOSE_PLAN_MESSAGE
from shop_bot.core.exceptions import ServiceError
from shop_bot.db.catalog import get_plan_by_id, get_plans
from shop_bot.db.repositories import get_user
from shop_bot.db.settings import get_setting
from shop_bot.db.subscriptions import get_key_by_id
from shop_bot.integrations.payments import PROVIDERS
from shop_bot.services.orders import price_for_user
from shop_bot.services.payments import checkout, payment_methods

EMAIL_PROMPT = "📧 Пожалуйста, введите ваш email для отправки чека об оплате.\n\nЕсли вы не хотите указывать почту, нажмите кнопку ниже."


def get_router():
    router = Router()

    async def show_plans(message, action="new", key_id=0):
        plans = get_plans()
        if not plans:
            raise ServiceError("❌ В данный момент нет доступных тарифов.")
        await message.edit_text(
            CHOOSE_PLAN_MESSAGE, reply_markup=keyboards.create_plans_keyboard(plans, action, key_id)
        )

    @router.callback_query(F.data == "buy_new_key")
    @registration_required
    async def buy(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        await transition(state, None, {"flow_key": callback.id})
        await show_plans(callback.message)

    @router.callback_query(F.data.regexp(r"^extend_key_\d+$"))
    @registration_required
    async def extend(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        key_id = int(callback.data.removeprefix("extend_key_"))
        key = get_key_by_id(key_id)
        if not key or key["user_id"] != callback.from_user.id:
            raise ServiceError("❌ Ошибка: Ключ не найден или не принадлежит вам.")
        if not key["remnawave_user_id"]:
            raise ServiceError("Ключ требует переноса в Remnawave. Обратитесь в поддержку.")
        await transition(state, None, {"flow_key": callback.id})
        await show_plans(callback.message, "extend", key_id)

    @router.callback_query(F.data.regexp(r"^buy_\d+_(new|extend)_\d+$"))
    @registration_required
    async def choose(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        _, plan_id, action, key_id = callback.data.split("_")
        plan = get_plan_by_id(int(plan_id))
        if not plan or not plan["enabled"]:
            raise ServiceError("Тариф недоступен.")
        if action == "extend":
            key = get_key_by_id(int(key_id))
            if not key or key["user_id"] != callback.from_user.id or not key["remnawave_user_id"]:
                raise ServiceError("Ключ не найден.")
        previous = await state.get_data()
        await transition(
            state,
            PaymentProcess.waiting_for_email,
            dict(
                plan_id=int(plan_id),
                action=action,
                key_id=int(key_id),
                flow_key=previous.get("flow_key", str(callback.message.message_id)),
                checkout_key=f"{callback.bot.id}:{callback.from_user.id}:{previous.get('flow_key', callback.message.message_id)}:{callback.data}",
            ),
        )
        await callback.message.edit_text(
            EMAIL_PROMPT, reply_markup=keyboards.create_skip_email_keyboard()
        )

    @router.callback_query(PaymentProcess.waiting_for_email, F.data == "back_to_plans")
    async def back(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        data = await state.get_data()
        await transition(state, None, {"flow_key": data.get("flow_key", callback.id)})
        await show_plans(callback.message, data.get("action", "new"), data.get("key_id", 0))

    async def options(message, state):
        data = await state.get_data()
        plan = get_plan_by_id(data.get("plan_id"))
        if not plan or not plan["enabled"]:
            await state.clear()
            raise ServiceError("Тариф недоступен.")
        price = price_for_user(get_user(message.chat.id), plan)
        text = CHOOSE_PAYMENT_METHOD_MESSAGE
        if price < plan["price"]:
            text = (
                f"🎉 Как приглашенному пользователю, на вашу первую покупку предоставляется скидка {get_setting('referral_discount')}%!\n"
                f"Старая цена: <s>{plan['price']:.2f} RUB</s>\n<b>Новая цена: {price:.2f} RUB</b>\n\n"
            ) + text
        await state.set_state(PaymentProcess.waiting_for_payment_method)
        await message.answer(
            text,
            reply_markup=keyboards.create_payment_method_keyboard(
                payment_methods(), data["action"], data["key_id"]
            ),
        )

    @router.message(PaymentProcess.waiting_for_email)
    @registration_required
    async def email(message: types.Message, state: FSMContext):
        if not is_valid_email(message.text):
            await message.answer(
                "Пожалуйста, введите корректный email или нажмите кнопку ниже.",
                reply_markup=keyboards.create_skip_email_keyboard(),
            )
            return
        await state.update_data(customer_email=message.text)
        await options(message, state)

    @router.callback_query(PaymentProcess.waiting_for_email, F.data == "skip_email")
    async def skip(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        await state.update_data(customer_email=None)
        await options(callback.message, state)

    @router.callback_query(
        PaymentProcess.waiting_for_payment_method, F.data == "back_to_email_prompt"
    )
    async def back_email(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer()
        await state.set_state(PaymentProcess.waiting_for_email)
        await callback.message.edit_text(
            EMAIL_PROMPT, reply_markup=keyboards.create_skip_email_keyboard()
        )

    @router.callback_query(
        PaymentProcess.waiting_for_payment_method,
        F.data.in_({f"pay_{provider}" for provider in PROVIDERS}),
    )
    @registration_required
    async def pay(callback: types.CallbackQuery, state: FSMContext):
        await callback.answer("Создаю ссылку на оплату...")
        data = await state.get_data()
        invoice = await checkout(callback.from_user.id, data, callback.data.removeprefix("pay_"))
        await callback.message.edit_text(
            "Нажмите на кнопку ниже для оплаты:",
            reply_markup=keyboards.create_payment_keyboard(invoice.url),
        )

    return router
