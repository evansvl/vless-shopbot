from aiogram.fsm.state import State, StatesGroup


class Onboarding(StatesGroup):
    waiting_for_subscription_and_agreement = State()


class PaymentProcess(StatesGroup):
    waiting_for_email = State()
    waiting_for_payment_method = State()


class Broadcast(StatesGroup):
    waiting_for_message = State()
    waiting_for_button_option = State()
    waiting_for_button_text = State()
    waiting_for_button_url = State()
    waiting_for_confirmation = State()


class WithdrawStates(StatesGroup):
    waiting_for_details = State()


class TariffEditor(StatesGroup):
    field = State()
    confirm = State()


class AdminLookup(StatesGroup):
    query = State()
