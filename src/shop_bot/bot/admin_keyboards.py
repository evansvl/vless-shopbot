"""Small, consistent admin navigation keyboards."""

from shop_bot.bot.appearance import InlineKeyboardBuilder


def keyboard(rows, *, back="admin:home", home=True):
    builder = InlineKeyboardBuilder()
    for row in rows:
        for label, callback in row:
            builder.button(text=label[:64], callback_data=callback)
    sizes = [len(row) for row in rows]
    if back:
        builder.button(text="Назад", callback_data=back)
        if home:
            builder.button(text="Главное меню", callback_data="back_to_main_menu")
        sizes.append(2 if home else 1)
    if sizes:
        builder.adjust(*sizes)
    return builder.as_markup()


def home():
    return keyboard(
        [
            [("Статистика", "admin:stats")],
            [("Топ рефералов", "admin:referrals:1"), ("Рассылки", "admin:broadcasts")],
            [("Тарифы", "admin:tariffs:1"), ("Пользователи", "admin:users")],
            [("Настройки", "admin:settings"), ("Сообщения", "admin:messages")],
        ],
        back="back_to_main_menu",
        home=True,
    )
