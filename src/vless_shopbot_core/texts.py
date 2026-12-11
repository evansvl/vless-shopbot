"""Bot text catalog: one key per text, default Russian wording, named placeholders (spec 8.4).

Every user-facing text of the customer bot lives here so a hosted tenant can override it from
the cabinet and a standalone owner from the settings screen. Message texts are Telegram HTML;
button labels, captions and alerts are plain text. Heading and button emoji are not part of the
texts: the theme adds them (the old bot's ``theme.ICONS``), so a custom emoji never breaks a text.

- ``render(key, params, overrides)`` picks the tenant override or the default and substitutes
  the placeholders; values are HTML-escaped in HTML texts unless wrapped in ``Html``
  (wrap a rendered HTML text with ``Html`` before passing it as a value of another).
- ``validate_override`` / ``override_errors`` check a tenant text: only the placeholders of that
  key, required placeholders kept, braces paired, Telegram HTML tags only and balanced.
- ``form_fields()`` describes the keys for the cabinet and standalone settings form.

Placeholders use ``{name}``; a literal brace is written twice: ``{{`` or ``}}``.
"""

from __future__ import annotations

import html
import logging
import re
import string
from collections.abc import Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from types import MappingProxyType

_log = logging.getLogger(__name__)

# Telegram limits: a message text and a callback alert / button label.
MESSAGE_LIMIT = 4096
PLAIN_LIMIT = 200
BUTTON_LIMIT = 64
INVOICE_TITLE_LIMIT = 32
INVOICE_DESCRIPTION_LIMIT = 255


class TextError(ValueError):
    """A text or override is invalid; ``message`` is a Russian explanation for the form."""

    def __init__(self, key: str, message: str):
        super().__init__(f"{key}: {message}")
        self.key = key
        self.message = message


class Html(str):
    """A trusted HTML fragment: ``render`` inserts it without escaping."""

    __slots__ = ()


@dataclass(frozen=True, slots=True)
class Placeholder:
    name: str
    description: str


@dataclass(frozen=True, slots=True)
class Text:
    key: str
    screen: str
    title: str
    default: str
    placeholders: tuple[str, ...] = ()
    required: tuple[str, ...] = ()
    plain: bool = False
    limit: int = MESSAGE_LIMIT
    # Placeholder shortened with an ellipsis so the rendered text fits ``limit``.
    fit: str | None = None


# Placeholder names and their descriptions for the form. The first six are from spec 8.4.
PLACEHOLDERS: Mapping[str, Placeholder] = MappingProxyType(
    {
        p.name: p
        for p in (
            Placeholder("brand", "название бота"),
            Placeholder("n", "число или номер"),
            Placeholder("expires_at", "дата и время окончания"),
            Placeholder("days_left", "сколько осталось, например «осталось 3 дня»"),
            Placeholder("link", "ссылка"),
            Placeholder("stars", "сумма в звёздах"),
            Placeholder("amount", "сумма с валютой, например «75,00 ₽»"),
            Placeholder("min", "наименьшая сумма"),
            Placeholder("percent", "процент"),
            Placeholder("name", "название подписки или тарифа"),
            Placeholder("product", "название тарифа"),
            Placeholder("status", "состояние"),
            Placeholder("devices", "число устройств"),
            Placeholder("devices_text", "число устройств со словом „устройство“"),
            Placeholder("device", "название устройства"),
            Placeholder("traffic", "трафик"),
            Placeholder("limit", "лимит"),
            Placeholder("observed_at", "время данных панели"),
            Placeholder("order", "номер заказа"),
            Placeholder("method", "способ оплаты"),
            Placeholder("code", "промокод"),
            Placeholder("reward", "награда"),
            Placeholder("subscription", "подписка"),
            Placeholder("platform", "платформа"),
            Placeholder("days", "срок в днях, например «30 дней»"),
            Placeholder("details", "подсказка по реквизитам"),
            Placeholder("reason", "причина"),
            Placeholder("discounts", "скидки за срок по периодам"),
            Placeholder("period_discounts", "строка о скидках за срок"),
            Placeholder("referral_terms", "строка об условиях вознаграждения"),
            Placeholder("invited", "число приглашённых"),
            Placeholder("earned", "начислено, сумма с валютой"),
        )
    }
)

# Screens in the order of the form; the value is the group title.
SCREENS: Mapping[str, str] = MappingProxyType(
    {
        "start": "Приветствие и документы",
        "access": "Канал и блокировка",
        "menu": "Главное меню",
        "documents": "Документы",
        "catalog": "Каталог",
        "checkout": "Оформление заказа",
        "order": "Заказ и оплата",
        "subscriptions": "Подписки",
        "connect": "Подключение",
        "devices": "Устройства",
        "recurring": "Автопродление",
        "profile": "Профиль",
        "bonuses": "Бонусы",
        "referral": "Реферальная система",
        "withdrawal": "Вывод реферального баланса",
        "balance": "Баланс",
        "promo": "Промокод",
        "help": "FAQ и «О проекте»",
        "support": "Поддержка",
        "claim": "Привязка старой подписки",
        "reminders": "Напоминания",
        "account": "Связь с кабинетом",
        "errors": "Ошибки и служебные сообщения",
    }
)


def _html(key, screen, title, default, *placeholders, required=()):
    return Text(key, screen, title, default, tuple(placeholders), tuple(required))


def _plain(key, screen, title, default, *placeholders, limit=PLAIN_LIMIT, required=(), fit=None):
    return Text(key, screen, title, default, tuple(placeholders), tuple(required), True, limit, fit)


def _button(key, screen, title, default, *placeholders, required=()):
    return _plain(key, screen, title, default, *placeholders, limit=BUTTON_LIMIT, required=required)


_CATALOG = (
    # --- start: welcome and consent to the documents (spec 8.3, 8.6)
    _html("legal_title", "start", "Заголовок приветствия", "Добро пожаловать в {brand}", "brand"),
    _html(
        "legal_body",
        "start",
        "Текст приветствия",
        "Перед использованием сервиса ознакомьтесь с Пользовательским соглашением и Политикой "
        "конфиденциальности.\n\nНажимая «Принимаю условия», вы подтверждаете согласие с указанными "
        "документами.\n\nДействующие подписки: /subscriptions. Помощь: /help.",
        "brand",
    ),
    _html(
        "legal_unavailable",
        "start",
        "Документы не настроены",
        "Документы временно не настроены. Новые покупки недоступны. Действующие подписки: "
        "/subscriptions.",
    ),
    _html(
        "legal_draft",
        "start",
        "Опубликованы тестовые документы",
        "⚠️ Сейчас опубликованы тестовые заглушки. Их нужно заменить утверждёнными документами "
        "перед публичным запуском.",
    ),
    _button("button_accept_legal", "start", "Кнопка согласия", "Принимаю условия"),
    _button("button_terms", "start", "Кнопка соглашения", "Пользовательское соглашение"),
    _button("button_policy", "start", "Кнопка политики", "Политика конфиденциальности"),
    _button("button_refund", "start", "Кнопка возвратов", "Возвраты"),
    # --- access: mandatory channel subscription and ban (spec 8.3)
    _html("channel_title", "access", "Заголовок подписки на канал", "Подписка на канал"),
    _html(
        "channel_required",
        "access",
        "Нужна подписка на канал",
        "Подпишитесь на канал, чтобы пользоваться ботом.",
        "brand",
    ),
    _html(
        "channel_check_failed",
        "access",
        "Проверка подписки не удалась",
        "Не удалось проверить подписку на канал. Попробуйте позже или обратитесь в поддержку.",
    ),
    _html(
        "channel_not_configured",
        "access",
        "Канал не настроен",
        "Не удалось проверить подписку на канал. Обратитесь в поддержку.",
    ),
    _button("button_channel_joined", "access", "Кнопка «Я подписался»", "Я подписался"),
    _button("button_channel_open", "access", "Кнопка перехода в канал", "Перейти в канал"),
    _plain(
        "channel_not_joined",
        "access",
        "Подписка на канал не найдена",
        "Подписка на канал пока не видна. Подпишитесь и нажмите кнопку ещё раз.",
    ),
    _html(
        "banned",
        "access",
        "Пользователь заблокирован",
        "Вы заблокированы и не можете использовать этого бота.",
        "brand",
    ),
    # --- menu (spec 8.3)
    _html("menu_title", "menu", "Заголовок меню", "Меню {brand}", "brand"),
    _html(
        "welcome",
        "menu",
        "Текст главного меню",
        "Ваш VPN, подписки и платежи — в одном месте.",
        "brand",
    ),
    _html(
        "menu_expiry",
        "menu",
        "Срок подписки в меню",
        "Подписка действует до {expires_at}.",
        "expires_at",
        "days_left",
    ),
    _html(
        "menu_expiry_more",
        "menu",
        "Срок в меню при нескольких подписках",
        "Ближайшая подписка действует до {expires_at}. Ещё подписок: {n}.",
        "expires_at",
        "days_left",
        "n",
    ),
    _html(
        "menu_held",
        "menu",
        "Состояние в меню, когда все подписки удержаны",
        "Состояние подписки: {status}. Подробности в разделе «Мои подписки».",
        "status",
    ),
    _button("button_catalog", "menu", "Кнопка каталога", "Каталог"),
    _button("button_trial", "menu", "Кнопка пробного периода", "Пробный период"),
    _button("button_subscriptions", "menu", "Кнопка подписок", "Мои подписки ({n})", "n"),
    _button("button_profile", "menu", "Кнопка профиля", "Профиль"),
    _button("button_bonuses", "menu", "Кнопка бонусов", "Бонусы"),
    _button("button_balance", "menu", "Кнопка баланса", "Баланс"),
    _button("button_promo", "menu", "Кнопка промокода", "Промокод"),
    _button("button_faq", "menu", "Кнопка FAQ", "FAQ"),
    _button("button_documents", "menu", "Кнопка документов", "Документы"),
    _button("button_support", "menu", "Кнопка поддержки", "Поддержка"),
    _button("button_back", "menu", "Кнопка «Назад»", "Назад"),
    _button("button_main", "menu", "Кнопка главного меню", "Главное меню"),
    # --- documents (spec 8.6)
    _html("documents_title", "documents", "Заголовок раздела", "Документы"),
    _html(
        "documents_body",
        "documents",
        "Текст раздела",
        "Здесь пользовательское соглашение, политика конфиденциальности и условия возврата.",
        "brand",
    ),
    _html(
        "documents_unavailable",
        "documents",
        "Документы не опубликованы",
        "Документы пока не опубликованы.",
    ),
    # --- catalog
    _html("catalog_title", "catalog", "Заголовок каталога", "Выберите тариф"),
    _html("catalog_empty", "catalog", "Нет тарифов", "Нет доступных тарифов."),
    _html(
        "product_unavailable_title", "catalog", "Тариф недоступен: заголовок", "Тариф недоступен"
    ),
    _html(
        "product_unavailable",
        "catalog",
        "Тариф недоступен: текст",
        "Вернитесь в каталог и выберите доступный тариф.",
    ),
    _html("periods_title", "catalog", "Заголовок выбора периода", "Выберите период"),
    _html(
        "periods_notice",
        "catalog",
        "Текст выбора периода",
        "Дополнительные скидки и бонусы применяются в расчёте. Итоговую сумму покажем перед "
        "подтверждением.",
    ),
    _plain(
        "period_price_pending", "catalog", "Цена периода неизвестна", "цена уточняется в расчёте"
    ),
    _plain(
        "period_discount",
        "catalog",
        "Скидка периода на кнопке",
        "скидка {percent}%",
        "percent",
    ),
    # Devices of a tariff on its screen (spec 3.3, row 3.4). `devices_text` is the number with
    # the declined word («4 устройства»), `devices` the bare number: an override written when
    # `devices` was the only placeholder still renders, and the word is never doubled.
    _html(
        "tariff_devices_extra",
        "catalog",
        "Устройства тарифа с докупкой",
        "{devices_text} включено, +{amount}/мес за каждое следующее.",
        "devices_text",
        "amount",
        "devices",
    ),
    _html(
        "tariff_devices_included",
        "catalog",
        "Устройства тарифа без докупки",
        "{devices_text} включено.",
        "devices_text",
        "devices",
    ),
    _html("tariff_devices_unlimited", "catalog", "Тариф без лимита", "Без лимита устройств."),
    # --- checkout: payment sources, method, quote
    _html("payment_sources_title", "checkout", "Заголовок источников оплаты", "Источники оплаты"),
    _html(
        "payment_sources_bonus",
        "checkout",
        "Бонусы к оплате",
        "Бонусы: {amount}. Допустимую сумму проверит сервер.",
        "amount",
    ),
    _html(
        "payment_sources_credit_only",
        "checkout",
        "Только денежный остаток",
        "Выберите способ использования денежного остатка.",
    ),
    _html(
        "payment_sources_credit",
        "checkout",
        "Денежный остаток",
        "Денежный остаток: {amount}.",
        "amount",
    ),
    _html(
        "payment_sources_credit_currency",
        "checkout",
        "Остаток без валюты",
        "Денежный остаток требует проверки валюты владельцем перед использованием.",
    ),
    _html(
        "payment_sources_promo",
        "checkout",
        "Промокод в расчёте",
        "Активированный промокод учитывается сервером при расчёте подходящего заказа.",
    ),
    _button("button_without_bonus", "checkout", "Кнопка «Без бонусов»", "Без бонусов"),
    _button("button_without_credit", "checkout", "Кнопка без остатка", "Оплатить без остатка"),
    _button("button_bonus_max", "checkout", "Кнопка бонусов", "Использовать допустимые бонусы"),
    _button("button_cash_max", "checkout", "Кнопка остатка", "Использовать денежный остаток"),
    _button(
        "button_bonus_cash_max", "checkout", "Кнопка бонусов и остатка", "Бонусы и денежный остаток"
    ),
    _html(
        "bonus_auto_unavailable",
        "checkout",
        "Автовыбор бонусов недоступен",
        "Автоматический выбор суммы пока недоступен. Выберите заказ без бонусов или используйте "
        "кабинет.",
    ),
    _html("payment_method_title", "checkout", "Заголовок способа оплаты", "Способ оплаты"),
    _html(
        "payment_method_body",
        "checkout",
        "Текст способа оплаты",
        "Выберите способ оплаты. Итоговую стоимость и скидку рассчитает сервер.",
    ),
    _html("payment_method_unavailable", "checkout", "Способ недоступен", "Временно недоступен"),
    _html(
        "payment_methods_none",
        "checkout",
        "Нет способов оплаты",
        "Способы оплаты временно недоступны.",
    ),
    _html(
        "payment_stars_limit",
        "checkout",
        "Сумма больше одного счёта в звёздах",
        "Звёздами Telegram можно оплатить не больше {limit} за раз. Здесь нужно {stars}.",
        "limit",
        "stars",
    ),
    _html(
        "payment_methods_other_none",
        "checkout",
        "Других способов оплаты нет",
        "Других способов оплаты сейчас нет.",
    ),
    _html(
        "payment_stars_only",
        "checkout",
        "Тариф только в звёздах при включённом балансе",
        "Этот тариф сейчас нельзя купить. Его цена указана только в звёздах, а заказы "
        "оплачиваются с баланса. Напишите в поддержку.",
    ),
    _html(
        "payment_credit_insufficient",
        "checkout",
        "Остатка не хватает",
        "Денежный остаток не покрывает заказ целиком. Для оплаты нужен доступный способ оплаты.",
    ),
    _button("pay_stars", "checkout", "Способ оплаты звёздами", "Звёзды Telegram"),
    _button("button_pay_balance", "checkout", "Способ оплаты с баланса", "С баланса"),
    _button(
        "button_topup_and_pay",
        "checkout",
        "Кнопка «Пополнить и оплатить»",
        "Пополнить на {amount} и оплатить",
        "amount",
        required=("amount",),
    ),
    _html("quote_title", "checkout", "Заголовок расчёта", "Проверьте заказ"),
    _html("quote_target", "checkout", "Строка «Подписка»", "Подписка"),
    _html("quote_period", "checkout", "Строка «Период»", "Период"),
    _html("quote_price", "checkout", "Строка «Стоимость»", "Стоимость"),
    _html("quote_discount", "checkout", "Строка «Скидка»", "Скидка"),
    _html("quote_period_discount", "checkout", "Строка скидки за период", "Скидка за период"),
    _html("quote_other_discounts", "checkout", "Строка других скидок", "Другие скидки"),
    _html(
        "quote_discount_near_expiry_renewal",
        "checkout",
        "Строка скидки на продление",
        "Скидка на продление",
    ),
    _html(
        "quote_discount_renewal_campaign",
        "checkout",
        "Строка кампании продления",
        "Кампания продления",
    ),
    _html("quote_discount_loyalty", "checkout", "Строка скидки за стаж", "Скидка за стаж"),
    _html(
        "quote_discount_configured_secondary",
        "checkout",
        "Строка скидки по условиям тарифа",
        "Скидка по условиям тарифа",
    ),
    _html("quote_bonus", "checkout", "Строка бонусов", "Бонусы со счёта"),
    _html("quote_credit", "checkout", "Строка остатка", "Денежный остаток"),
    _html("quote_total", "checkout", "Строка «Итого»", "Итого"),
    _html("quote_devices", "checkout", "Строка устройств", "Устройств"),
    _html("quote_expiry", "checkout", "Строка срока", "Срок после операции"),
    _html("quote_validity", "checkout", "Строка действия расчёта", "Расчёт действует до"),
    _html("quote_new_subscription", "checkout", "Новая подписка", "Новая отдельная подписка"),
    _html(
        "quote_remaining_term", "checkout", "Период при смене тарифа", "Остаток оплаченного срока"
    ),
    _html(
        "quote_payment_method",
        "checkout",
        "Способ оплаты в расчёте",
        "Способ оплаты: {method}\nСкидка за способ оплаты: {amount}",
        "method",
        "amount",
    ),
    _html(
        "checkout_legal",
        "checkout",
        "Согласие при заказе",
        "Оплачивая, вы принимаете пользовательское соглашение.",
    ),
    _button("button_create_order", "checkout", "Кнопка создания заказа", "Создать заказ"),
    _button("button_change_method", "checkout", "Кнопка смены способа", "Изменить способ оплаты"),
    _html("checkout_stale_title", "checkout", "Расчёт устарел", "Расчёт устарел"),
    # Lines of a quote by `QuoteLine.kind` and its warnings (spec 3.3, 8.5, row 3.4).
    _html("quote_line_devices", "checkout", "Строка доп. устройств", "Доп. устройства"),
    _html(
        "quote_line_devices_midterm",
        "checkout",
        "Строка доп. устройств за остаток срока",
        "Доп. устройства до конца срока",
    ),
    _html("quote_line_welcome", "checkout", "Строка скидки приглашённому", "Скидка приглашённому"),
    _html("quote_line_promo", "checkout", "Строка промокода", "Промокод {code}", "code"),
    _html("quote_line_upgrade", "checkout", "Строка доплаты за тариф", "Доплата за смену тарифа"),
    _html(
        "quote_line_minimum",
        "checkout",
        "Строка до минимального платежа",
        "До минимального платежа",
    ),
    _html("quote_line_other", "checkout", "Строка без подписи", "Прочее"),
    _html(
        "quote_warning_fewer_devices",
        "checkout",
        "Лимит устройств уменьшится",
        "Лимит устройств уменьшится до {n}.",
        "n",
    ),
    _html(
        "quote_warning_no_refund",
        "checkout",
        "Без возврата за устройства",
        "Новое число устройств начнёт действовать сразу. Деньги за остаток срока не возвращаются.",
    ),
    _button("button_confirm_order", "checkout", "Кнопка заказа без оплаты", "Подтвердить"),
    # --- order and payment result (spec 8.3 «результат оплаты»)
    _html("order_title", "order", "Заголовок заказа", "Ваш заказ"),
    _html(
        "order_summary",
        "order",
        "Сводка заказа",
        "Заказ: {order}\nСостояние: {status}\nИтого: {amount}",
        "order",
        "status",
        "amount",
    ),
    _html("order_pay_until", "order", "Строка срока оплаты", "Оплатить до"),
    _html(
        "order_after_payment",
        "order",
        "Ожидание оплаты по ссылке",
        "После оплаты статус обновится автоматически. Мы сообщим, когда доступ будет готов.",
    ),
    _html(
        "stars_invoice",
        "order",
        "Счёт в звёздах отправлен",
        "К оплате: {stars} ⭐. Счёт Telegram Stars отправлен отдельным сообщением от бота. "
        "Оплатите его, чтобы заказ выполнился автоматически.",
        "stars",
    ),
    # Bot API sendInvoice: title 1-32 characters, description up to 255.
    _plain(
        "stars_invoice_title",
        "order",
        "Название счёта в звёздах",
        "Подписка {brand}",
        "brand",
        limit=INVOICE_TITLE_LIMIT,
        fit="brand",
    ),
    _plain(
        "stars_topup_title",
        "order",
        "Название счёта пополнения в звёздах",
        "Пополнение баланса",
        limit=INVOICE_TITLE_LIMIT,
    ),
    _plain(
        "stars_invoice_description",
        "order",
        "Описание счёта в звёздах",
        "Оплата заказа {order}",
        "order",
        limit=INVOICE_DESCRIPTION_LIMIT,
        fit="order",
    ),
    _html(
        "order_link_pending",
        "order",
        "Ссылка на оплату не готова",
        "Ссылка на оплату пока недоступна. Заказ сохранён. Готовую ссылку пришлём отдельным "
        "сообщением.",
    ),
    _html(
        "order_paid_pending",
        "order",
        "Оплата получена, доступ готовится",
        "Оплата получена, подключаем VPN. Повторно оплачивать не нужно. Мы сообщим, когда доступ "
        "будет готов.",
    ),
    _html(
        "order_paid_ready",
        "order",
        "Оплата получена, доступ выдан",
        "Оплата получена. Доступ выдан. Откройте подписку для подключения VPN.",
    ),
    _html(
        "order_paid_review",
        "order",
        "Оплата получена, нужна проверка",
        "Оплата получена. Подключение требует проверки. Повторно оплачивать не нужно; обратитесь "
        "в поддержку.",
    ),
    _html(
        "order_payment_review",
        "order",
        "Платёж на проверке",
        "Платёж на проверке. Оплачивать заново не нужно: дождитесь решения или напишите в "
        "поддержку.",
    ),
    # Order states as the current bot names them; «Оплата возвращена» is new (row 3.5).
    _html("order_status_pending", "order", "Состояние: ждёт оплаты", "Ожидает оплаты"),
    _html("order_status_expired", "order", "Состояние: срок оплаты истёк", "Срок истёк"),
    _html("order_status_cancelled", "order", "Состояние: отменён", "Отменено"),
    _html("order_status_failed", "order", "Состояние: не удался", "Не удалось выполнить"),
    _html("order_status_refunded", "order", "Состояние: возвращён", "Оплата возвращена"),
    # Bot API answerPreCheckoutQuery: plain text the payer sees when the charge is refused.
    _plain(
        "stars_checkout_refused",
        "order",
        "Оплата звёздами отклонена",
        "Заказ устарел или сумма изменилась. Создайте новый заказ.",
    ),
    _html(
        "stars_payment_delayed",
        "order",
        "Оплата звёздами получена, но не записана сразу",
        "Оплата получена. Повторно оплачивать не нужно. Заказ проверяем, это может занять "
        "время. Если доступ не появится, напишите в поддержку.",
    ),
    _button("button_pay", "order", "Кнопка оплаты", "Оплатить"),
    _button("button_check_payment", "order", "Кнопка проверки оплаты", "Проверить оплату"),
    _button("button_order_support", "order", "Кнопка поддержки по заказу", "Поддержка по заказу"),
    _button("button_my_subscriptions", "order", "Кнопка «Мои подписки»", "Мои подписки"),
    _html(
        "subscription_ready",
        "order",
        "Подписка готова",
        "Подписка #{n} готова. Она действует до {expires_at}.\n\nСсылка для подключения:\n{link}",
        "n",
        "expires_at",
        "link",
        required=("link",),
    ),
    _html(
        "subscription_renewed",
        "order",
        "Подписка продлена",
        "Подписка #{n} продлена. Она действует до {expires_at}.",
        "n",
        "expires_at",
    ),
    _html(
        "subscription_delayed",
        "order",
        "Ссылка задерживается",
        "Оплата получена. Подписка #{n} ещё готовится. Ссылку пришлём сюда, когда она будет готова.",
        "n",
    ),
    _html(
        "stars_refunded",
        "order",
        "Звёзды возвращены",
        "Мы вернули {stars} ⭐ за заказ {order}. Звёзды уже на вашем счёте в Telegram.",
        "stars",
        "order",
    ),
    # --- subscriptions list and card
    _html("subscriptions_title", "subscriptions", "Заголовок списка", "Ваши подписки"),
    _html("subscriptions_title_short", "subscriptions", "Заголовок без выбора", "Подписки"),
    _html("subscriptions_choose", "subscriptions", "Выбор подписки", "Выберите подписку."),
    _html(
        "no_subscriptions",
        "subscriptions",
        "Подписок нет",
        "Подписок пока нет. Выберите тариф, чтобы начать.",
    ),
    _html(
        "subscription_deleted",
        "subscriptions",
        "Подписка удалена",
        "Подписка была удалена. Если это ошибка, обратитесь в поддержку.",
    ),
    _button(
        "subscription_button",
        "subscriptions",
        "Кнопка подписки",
        "{name} ({days_left})",
        "name",
        "days_left",
    ),
    _plain(
        "subscription_button_held",
        "subscriptions",
        "Кнопка удержанной подписки",
        "{name} ({status})",
        "name",
        "status",
    ),
    _button(
        "button_add_subscription", "subscriptions", "Кнопка новой подписки", "Добавить подписку"
    ),
    _button("subscription_number", "subscriptions", "Подписка без тарифа", "Подписка #{n}", "n"),
    _plain("subscription_active", "subscriptions", "Состояние: действует", "Действует"),
    _plain("subscription_expired", "subscriptions", "Состояние: истекла", "Срок истёк"),
    _plain("tariff_unknown", "subscriptions", "Тариф не задан", "Не указан"),
    # A subscription held for deletion from the panel, as the current bot shows it (row 3.8).
    _html(
        "subscription_held_card",
        "subscriptions",
        "Карточка удерживаемой подписки",
        "Тариф: {product}\nСостояние: {status}",
        "product",
        "status",
    ),
    _plain("subscription_state_archived", "subscriptions", "Состояние: архив", "Архив"),
    _plain("subscription_state_review", "subscriptions", "Состояние: на проверке", "На проверке"),
    _html(
        "retention_pending",
        "subscriptions",
        "Удаление из панели ожидает",
        "Удаление VPN-подписки ожидает обработки. Изменения этой подписки временно недоступны. "
        "Аккаунт и история платежей сохраняются. Уже принятые платежи не теряются.",
    ),
    _html(
        "retention_in_flight",
        "subscriptions",
        "Удаление из панели проверяется",
        "Результат удаления VPN-подписки проверяется. Изменения этой подписки временно "
        "недоступны. Аккаунт и история платежей сохраняются. Уже принятые платежи не теряются.",
    ),
    _html(
        "retention_review",
        "subscriptions",
        "Удаление из панели на проверке",
        "Удаление VPN-подписки требует проверки. Изменения этой подписки временно недоступны. "
        "Аккаунт и история платежей сохраняются. Уже принятые платежи не теряются.",
    ),
    _html(
        "retention_archived",
        "subscriptions",
        "Подписка удалена из панели",
        "VPN-подписка удалена из панели. Аккаунт и история платежей сохранены. Можно оформить "
        "новую подписку.",
    ),
    _plain("devices_unlimited", "subscriptions", "Устройств без лимита", "Без ограничения"),
    _plain("traffic_unknown", "subscriptions", "Трафик неизвестен", "недоступен"),
    _html(
        "subscription_card",
        "subscriptions",
        "Карточка подписки",
        "Тариф: {product}\nСрок: {expires_at}\nУстройств: {devices}\nСостояние: {status}",
        "product",
        "expires_at",
        "devices",
        "status",
    ),
    _html(
        "subscription_name",
        "subscriptions",
        "Своё название подписки",
        "Название подписки: {name}",
        "name",
    ),
    _html(
        "subscription_traffic",
        "subscriptions",
        "Трафик подписки",
        "Трафик: {traffic}\nЛимит трафика: {limit}",
        "traffic",
        "limit",
    ),
    _html(
        "panel_observed",
        "subscriptions",
        "Время данных панели",
        "Данные панели: {observed_at}",
        "observed_at",
    ),
    _html(
        "panel_observed_unknown",
        "subscriptions",
        "Данных панели нет",
        "Данные панели: пока недоступны",
    ),
    _html(
        "connection_help",
        "subscriptions",
        "Нет первого подключения",
        "Подписка создана больше суток назад, но первого подключения пока нет. Откройте инструкцию "
        "подключения. Если нужна помощь, обратитесь в поддержку.",
    ),
    _button("button_renew", "subscriptions", "Кнопка продления", "Продлить"),
    _button("button_devices", "subscriptions", "Кнопка устройств", "Устройства"),
    _button("button_upgrade", "subscriptions", "Кнопка повышения тарифа", "Повысить тариф"),
    _button("button_downgrade", "subscriptions", "Кнопка понижения тарифа", "Понизить тариф"),
    _button(
        "button_subscription_support",
        "subscriptions",
        "Кнопка поддержки по подписке",
        "Поддержка по подписке",
    ),
    # --- connect
    _html("connect_title", "connect", "Заголовок подключения", "Подключить подписку"),
    _button("button_connect", "connect", "Кнопка подключения", "Подключить подписку"),
    _html(
        "connect_instructions",
        "connect",
        "Инструкция подключения",
        "1. Установите совместимый VPN-клиент, например Incy или Happ.\n2. Откройте или скопируйте "
        "личную ссылку подписки и импортируйте её в клиент.\n3. Выберите локацию и подключитесь.",
    ),
    _html(
        "connect_copy",
        "connect",
        "Как скопировать ссылку",
        "Нажмите на ссылку в блоке ниже, чтобы скопировать её. Добавьте её в VPN-приложение как "
        "подписку.",
    ),
    _html(
        "connect_unavailable",
        "connect",
        "Ссылка не готова",
        "Ссылка пока недоступна. Состояние выдачи доступа можно проверить в подписке.",
    ),
    _html(
        "connect_choose_platform",
        "connect",
        "Выбор платформы",
        "Выберите платформу для подключения.",
    ),
    _html(
        "connect_choose_app",
        "connect",
        "Выбор приложения",
        "{platform} — выберите приложение.",
        "platform",
    ),
    _button("button_qr", "connect", "Кнопка QR-кода", "QR-код подключения"),
    _plain("qr_caption", "connect", "Подпись QR-кода", "QR-код подключения."),
    _button("button_open_subscription", "connect", "Кнопка открытия подписки", "Открыть подписку"),
    _button("button_copy_link", "connect", "Кнопка копирования ссылки", "Скопировать ссылку"),
    _html(
        "connection_link_unavailable",
        "connect",
        "Личной ссылки нет",
        "Личная ссылка подключения пока недоступна.",
    ),
    # --- devices
    _html("devices_title", "devices", "Заголовок устройств", "Устройства"),
    _html("devices_limit", "devices", "Лимит устройств", "Лимит: {limit}", "limit"),
    _html("devices_none", "devices", "Устройств нет", "Активных устройств нет."),
    _html(
        "devices_unknown",
        "devices",
        "Список недоступен",
        "Актуальный список устройств недоступен. Обновите данные панели.",
    ),
    _html("devices_traffic", "devices", "Трафик", "Трафик: {traffic}", "traffic"),
    _html(
        "rotation_review",
        "devices",
        "Обновление ссылки на проверке",
        "Обновление ссылки: требуется ручная проверка; повторный запрос запрещён.",
    ),
    _html(
        "rotation_pending",
        "devices",
        "Обновление ссылки ожидается",
        "Обновление ссылки: ожидается подтверждение панели.",
    ),
    _button("button_revoke", "devices", "Кнопка отключения", "Отключить: {device}", "device"),
    _button("button_revoke_all", "devices", "Кнопка «Отключить все»", "Отключить все"),
    _button("button_rotate", "devices", "Кнопка новой ссылки", "Сбросить ссылку"),
    _button("button_refresh_list", "devices", "Кнопка обновления списка", "Обновить список"),
    _button("button_device_add", "devices", "Кнопка докупки", "Докупить устройство"),
    # «Сколько устройств?» of a purchase, a renewal and a mid-term purchase (spec 3.3, row 3.4).
    _html("devices_choice_title", "devices", "Выбор числа устройств", "Сколько устройств?"),
    _html("devices_choice_body", "devices", "Выбрано устройств", "Выбрано устройств: {n}.", "n"),
    _html("devices_buy_title", "devices", "Докупка: заголовок", "Сколько устройств докупить?"),
    _html(
        "devices_buy_body",
        "devices",
        "Докупка: текст",
        "Сейчас в подписке: {limit}. Докупить: {n}.\nЦена считается за остаток срока подписки.",
        "limit",
        "n",
    ),
    _html(
        "devices_max_reached",
        "devices",
        "Докупать некуда",
        "В подписке уже наибольшее число устройств для этого тарифа.",
    ),
    _html(
        "devices_below_minimum",
        "devices",
        "Докупка меньше минимального платежа",
        "Сумма докупки меньше минимального платежа. Добавить устройства можно при продлении.",
    ),
    _button("button_fewer", "devices", "Кнопка «Меньше»", "Меньше"),
    _button("button_more", "devices", "Кнопка «Больше»", "Больше"),
    _button("button_continue", "devices", "Кнопка «Продолжить»", "Продолжить"),
    _button("button_prev", "devices", "Кнопка «Предыдущие»", "Предыдущие"),
    _button("button_next", "devices", "Кнопка «Далее»", "Далее"),
    _html("revoke_confirm_title", "devices", "Подтверждение отключения", "Отключить устройства?"),
    _html(
        "revoke_confirm_body",
        "devices",
        "Текст подтверждения отключения",
        "Выбрано устройств: {n}. После вашего подтверждения отвязка выполняется автоматически; "
        "одобрение владельца не требуется. Каждая отвязка учитывается отдельно. Оплаченный срок "
        "сохраняется.",
        "n",
    ),
    _button("button_revoke_confirm", "devices", "Кнопка подтверждения", "Подтвердить отключение"),
    _html("rotate_confirm_title", "devices", "Подтверждение новой ссылки", "Сбросить ссылку?"),
    _html(
        "rotate_confirm_body",
        "devices",
        "Текст подтверждения новой ссылки",
        "После подтверждённого перевыпуска старая ссылка перестанет работать. Потребуется заново "
        "импортировать новую ссылку во все приложения. Оплаченный срок, тариф и лимит устройств "
        "сохраняются.",
    ),
    _button("button_rotate_confirm", "devices", "Кнопка подтверждения", "Подтвердить сброс"),
    _html("rotate_title", "devices", "Заголовок обновления ссылки", "Обновление ссылки"),
    _html(
        "operation_pending",
        "devices",
        "Запрос ждёт панель",
        "Запрос сохранён. Ожидается подтверждение панели; действие ещё не завершено.",
    ),
    _html(
        "operation_review",
        "devices",
        "Запрос на проверке",
        "Результат панели требует проверки. Повторный запрос не отправляйте.",
    ),
    _html("revoke_done", "devices", "Отключено", "Отключение подтверждено панелью."),
    _button("button_refresh_status", "devices", "Кнопка обновления статуса", "Обновить статус"),
    _html(
        "device_quote_unavailable",
        "devices",
        "Докупка недоступна",
        "Расчёт временно недоступен: нет настроенных периодов.",
    ),
    _html(
        "devices_unavailable",
        "devices",
        "Управление недоступно",
        "Управление устройствами временно недоступно.",
    ),
    _html(
        "devices_panel_unavailable",
        "devices",
        "Панель недоступна",
        "Панель временно недоступна. Отвязка не отправлена. Попробуйте обновить список позже.",
    ),
    _html(
        "devices_unlink_review",
        "devices",
        "Нужна проверка",
        "Данные этой подписки в панели требуют проверки. Отвязка не отправлена. Если устройство "
        "нужно отключить срочно, напишите в поддержку.",
    ),
    _html(
        "devices_changed",
        "devices",
        "Список изменился",
        "Список устройств изменился. Обновите его и подтвердите действие заново.",
    ),
    _html(
        "devices_unlink_blocked",
        "devices",
        "Отвязка ограничена",
        "Отвязка устройств ограничена владельцем. Обратитесь в поддержку.",
    ),
    _html(
        "rotate_unavailable",
        "devices",
        "Новая ссылка недоступна",
        "Обновление ссылки сейчас недоступно. Обновите список устройств.",
    ),
    _html(
        "rotation_in_progress",
        "devices",
        "Новая ссылка уже готовится",
        "Обновление ссылки ожидает завершения или проверки.",
    ),
    _html(
        "confirmation_required",
        "devices",
        "Нужно подтверждение",
        "Выберите действие и подтвердите его заново.",
    ),
    # --- recurring payments (standalone providers with saved consent)
    _button("button_recurring_off", "recurring", "Кнопка отключения", "Отключить автопродление"),
    _button("button_recurring_on", "recurring", "Кнопка включения", "Включить автопродление"),
    _button(
        "button_archived_agreements",
        "recurring",
        "Кнопка удалённых подписок",
        "Автопродление удалённых подписок",
    ),
    _html("recurring_title", "recurring", "Заголовок", "Автопродление"),
    _html(
        "archived_agreements_body",
        "recurring",
        "Согласия удалённых подписок",
        "Действующие согласия можно отменить.",
    ),
    _html(
        "recurring_off_title", "recurring", "Подтверждение отключения", "Отключить автопродление?"
    ),
    _html(
        "recurring_on_title", "recurring", "Подтверждение включения", "Подключить автопродление?"
    ),
    _html(
        "recurring_confirm_body",
        "recurring",
        "Текст подтверждения",
        "Оплаченный доступ сохраняется. Действие относится только к выбранной подписке.",
    ),
    _button("button_recurring_off_confirm", "recurring", "Кнопка отмены", "Подтвердить отмену"),
    _button(
        "button_recurring_on_confirm", "recurring", "Кнопка подключения", "Подтвердить подключение"
    ),
    _html("recurring_cancelled", "recurring", "Отмена подтверждена", "Отмена подтверждена."),
    _html(
        "recurring_cancel_pending",
        "recurring",
        "Отмена ожидается",
        "Запрос отмены сохранён. Подтверждение провайдера ещё ожидается; проверяйте состояние в "
        "подписке.",
    ),
    _html(
        "recurring_enroll_pending",
        "recurring",
        "Подключение ожидается",
        "Подключение требует подтверждения согласия у платёжного провайдера. Проверьте состояние "
        "в подписке.",
    ),
    _html(
        "recurring_unavailable",
        "recurring",
        "Автопродление недоступно",
        "Новые подключения автопродления сейчас недоступны. Действующие согласия можно отменить.",
    ),
    # --- profile
    _html("profile_title", "profile", "Заголовок профиля", "Профиль"),
    _html("profile_account", "profile", "Строка аккаунта", "Аккаунт"),
    _html("profile_email", "profile", "Строка почты", "Email"),
    _html("profile_email_none", "profile", "Почта не привязана", "Не привязан"),
    _html("profile_bonus", "profile", "Строка бонусов", "Бонусный баланс"),
    _html("profile_spent", "profile", "Строка «Потрачено»", "Потрачено"),
    _button("button_referral", "profile", "Кнопка рефералки", "Реферальная система"),
    _button("button_link_accounts", "profile", "Кнопка связи аккаунтов", "Связать аккаунты"),
    _button(
        "button_account_settings",
        "profile",
        "Кнопка настроек аккаунта",
        "Email, Telegram и активные сеансы",
    ),
    # --- bonuses
    _html("bonuses_title", "bonuses", "Заголовок бонусов", "Бонусы"),
    _html("bonuses_balance", "bonuses", "Бонусный баланс", "Бонусный баланс: {amount}", "amount"),
    _html(
        "bonuses_reserved",
        "bonuses",
        "Бонусы в резерве",
        "Зарезервировано в заказах: {amount}",
        "amount",
    ),
    _html(
        "bonuses_referral_total",
        "bonuses",
        "Начислено от рефералов",
        "От рефералов начислено всего: {amount}",
        "amount",
    ),
    _html(
        "bonuses_promo",
        "bonuses",
        "Активный промокод",
        "Промокод {code}: {reward}",
        "code",
        "reward",
    ),
    _html(
        "bonuses_guide",
        "bonuses",
        "Как тратить бонусы",
        "Доступную скидку и сумму списания покажем в расчёте заказа.",
    ),
    # --- referral (spec 4.14)
    _html("referral_title", "referral", "Заголовок рефералки", "Реферальная система"),
    _html(
        "referral_guide",
        "referral",
        "Описание рефералки",
        "Приглашайте друзей по личной ссылке. Вознаграждение начисляется после подтверждённой "
        "оплаты согласно условиям программы.",
    ),
    _html("referral_reward", "referral", "Строка вознаграждения", "Вознаграждение"),
    _html("referral_level", "referral", "Строка уровня", "Уровень {n}", "n"),
    _html("referral_invited", "referral", "Строка приглашённых", "Приглашено"),
    _html("referral_rewarded", "referral", "Строка начислений", "Начислено"),
    _html("referral_balance", "referral", "Строка реферального баланса", "Реферальный баланс"),
    _html("referral_link", "referral", "Подпись ссылки", "Личная ссылка приглашения"),
    _html(
        "referral_unavailable",
        "referral",
        "Ссылка недоступна",
        "Ссылка приглашения временно недоступна. Попробуйте открыть этот раздел позже.",
    ),
    _button("button_my_invites", "referral", "Кнопка из FAQ", "Мои приглашения"),
    _html(
        "referral_levels_guide",
        "referral",
        "Что такое уровни",
        "Уровень 1: те, кого пригласили вы. Уровень 2 и дальше: те, кого пригласили они.",
    ),
    _html(
        "referral_level_value",
        "referral",
        "Строка уровня: процент, приглашённые, начисления",
        "{percent}%, приглашено {invited}, начислено {earned}",
        "percent",
        "invited",
        "earned",
    ),
    _html(
        "referral_welcome",
        "referral",
        "Скидка приглашённому",
        "Друг получит скидку {percent}% на первую оплату.",
        "percent",
    ),
    _html(
        "referral_payout_withdrawal",
        "referral",
        "Вознаграждение на реферальный баланс",
        "Вознаграждение идёт на реферальный баланс. Его можно вывести. Оплатить им подписку "
        "нельзя.",
    ),
    _html(
        "referral_payout_switched",
        "referral",
        "Вывод выключен, остаток можно вывести",
        "Новые начисления идут бонусами. Остаток реферального баланса можно вывести.",
    ),
    _html(
        "referral_program_off",
        "referral",
        "Программа выключена, остаток можно вывести",
        "Реферальная программа закрыта. Остаток реферального баланса можно вывести.",
    ),
    _html(
        "referral_balance_negative",
        "referral",
        "Реферальный баланс меньше нуля",
        "Баланс ушёл в минус из-за возврата оплаты. Вывод станет доступен, когда баланс снова "
        "будет выше минимума.",
    ),
    _html("referral_accounts", "referral", "Строка привязанных счетов", "Счета для вывода"),
    # --- referral withdrawal (spec 4.14)
    _button("button_payout_details", "withdrawal", "Кнопка реквизитов", "Привязать счёт"),
    _button("button_withdraw", "withdrawal", "Кнопка вывода", "Вывести"),
    _button("button_withdraw_cancel", "withdrawal", "Кнопка отмены заявки", "Отменить заявку"),
    _button(
        "button_withdraw_all",
        "withdrawal",
        "Кнопка вывода всего баланса",
        "Вывести всё: {amount}",
        "amount",
    ),
    _button("button_withdraw_confirm", "withdrawal", "Кнопка отправки заявки", "Отправить заявку"),
    _button("payout_method_sbp", "withdrawal", "Способ: СБП", "СБП"),
    _button("payout_method_card", "withdrawal", "Способ: карта", "Банковская карта"),
    _button("payout_method_usdt_trc20", "withdrawal", "Способ: USDT TRC20", "USDT TRC20"),
    _button("payout_method_ton", "withdrawal", "Способ: TON", "TON"),
    _html("payout_choose_method", "withdrawal", "Выбор способа", "Выберите способ вывода."),
    _plain(
        "payout_method_with_hint",
        "withdrawal",
        "Способ с привязанным счётом",
        "{method} · {details}",
        "method",
        "details",
        limit=BUTTON_LIMIT,
        fit="details",
    ),
    _html(
        "payout_details_prompt",
        "withdrawal",
        "Запрос реквизитов",
        "Пришлите реквизиты одним сообщением. {details}",
        "details",
    ),
    _html(
        "payout_hint_sbp",
        "withdrawal",
        "Подсказка для СБП",
        "Телефон и банк, например: +79001234567 Т-Банк.",
    ),
    _html("payout_hint_card", "withdrawal", "Подсказка для карты", "Номер карты."),
    _html(
        "payout_hint_usdt_trc20",
        "withdrawal",
        "Подсказка для USDT",
        "Адрес кошелька USDT в сети TRC20.",
    ),
    _html("payout_hint_ton", "withdrawal", "Подсказка для TON", "Адрес кошелька TON."),
    _html(
        "payout_details_saved",
        "withdrawal",
        "Реквизиты сохранены",
        "Реквизиты сохранены: {details}. Сообщение с ними мы удалили.",
        "details",
    ),
    _html(
        "payout_details_saved_kept",
        "withdrawal",
        "Реквизиты сохранены, сообщение не удалось удалить",
        "Реквизиты сохранены: {details}. Удалите сообщение с ними из чата.",
        "details",
    ),
    _html(
        "payout_details_delete_self",
        "withdrawal",
        "Просьба удалить сообщение с реквизитами",
        "Удалите сообщение с реквизитами из чата.",
    ),
    _html(
        "payout_details_invalid",
        "withdrawal",
        "Реквизиты не подошли",
        "Реквизиты не подошли. {details}",
        "details",
    ),
    _html(
        "withdraw_min",
        "withdrawal",
        "Минимум для вывода",
        "Вывод доступен от {min}.",
        "min",
        "method",
    ),
    _html(
        "withdraw_amount_prompt",
        "withdrawal",
        "Запрос суммы",
        "Введите сумму вывода. Доступно: {amount}. Минимум: {min}.",
        "amount",
        "min",
    ),
    _html(
        "withdraw_amount_invalid",
        "withdrawal",
        "Сумма не распознана",
        "Не получилось прочитать сумму. Напишите, например, 500 или 500,50.",
    ),
    _html(
        "withdraw_amount_low",
        "withdrawal",
        "Сумма меньше минимума",
        "Это меньше минимума для этого способа: {min}.",
        "min",
    ),
    _html(
        "withdraw_amount_high",
        "withdrawal",
        "Сумма больше баланса",
        "На реферальном балансе меньше. Доступно: {amount}.",
        "amount",
    ),
    _html(
        "withdraw_confirm",
        "withdrawal",
        "Подтверждение заявки",
        "Проверьте заявку.\nСумма: {amount}.\nКуда: {method}, {details}.\n"
        "До решения сумма будет в резерве.",
        "amount",
        "method",
        "details",
    ),
    _html(
        "withdraw_details_changed",
        "withdrawal",
        "Счёт изменился до отправки",
        "Счёт для вывода изменился. Проверьте заявку ещё раз.",
    ),
    _html(
        "withdraw_no_details",
        "withdrawal",
        "Нет привязанного счёта",
        "Сначала привяжите счёт для вывода.",
    ),
    _html(
        "withdraw_created",
        "withdrawal",
        "Заявка создана",
        "Заявка на вывод {amount} создана. Решение придёт сюда.",
        "amount",
        "method",
    ),
    _html(
        "withdraw_pending",
        "withdrawal",
        "Заявка в работе",
        "Заявка на вывод {amount} ждёт решения.",
        "amount",
        "method",
    ),
    _html(
        "withdraw_pending_to",
        "withdrawal",
        "Куда уйдёт заявка в работе",
        "Куда: {method}, {details}.",
        "method",
        "details",
    ),
    _html(
        "withdraw_method_off",
        "withdrawal",
        "Способ вывода выключен",
        "Этот способ вывода сейчас недоступен. Выберите другой.",
    ),
    _html(
        "withdraw_unavailable",
        "withdrawal",
        "Вывод недоступен",
        "Вывод сейчас недоступен. Напишите в поддержку.",
    ),
    _html(
        "withdraw_one_at_a_time",
        "withdrawal",
        "Уже есть заявка",
        "Одна заявка уже в работе. Дождитесь решения или отмените её.",
    ),
    _html(
        "withdraw_already_decided",
        "withdrawal",
        "Заявка уже закрыта",
        "Заявка уже закрыта. Решение пришло отдельным сообщением.",
    ),
    _html(
        "withdraw_cancelled",
        "withdrawal",
        "Заявка отменена",
        "Заявка отменена. {amount} вернулись на реферальный баланс.",
        "amount",
    ),
    _html(
        "withdraw_paid",
        "withdrawal",
        "Заявка выплачена",
        "Заявка на вывод {amount} выплачена.",
        "amount",
        "method",
    ),
    _html(
        "withdraw_rejected",
        "withdrawal",
        "Заявка отклонена",
        "Заявку на вывод {amount} отклонили. Причина: {reason}. Деньги вернулись на реферальный "
        "баланс.",
        "amount",
        "reason",
    ),
    _html(
        "withdraw_closed",
        "withdrawal",
        "Заявка отменена при закрытии бота",
        "Бот закрывается. Заявка на вывод {amount} отменена.",
        "amount",
    ),
    # --- balance (spec 4.13)
    _html("balance_title", "balance", "Заголовок баланса", "Баланс"),
    _html("balance_amount", "balance", "Сумма на балансе", "На балансе: {amount}", "amount"),
    _html(
        "balance_guide",
        "balance",
        "Описание баланса",
        "С баланса оплачиваются подписки, продления и устройства. Баланс не выводится.",
    ),
    _button("button_topup", "balance", "Кнопка пополнения", "Пополнить"),
    _button("button_balance_history", "balance", "Кнопка истории", "История операций"),
    _html("balance_history_title", "balance", "Заголовок истории", "История операций"),
    _html("balance_history_empty", "balance", "История пуста", "Операций пока нет."),
    # Kinds of «История операций»: balance_ledger and bonus_ledger rows (spec 3.3, 4.13).
    _plain("ledger_topup", "balance", "Операция: пополнение", "Пополнение"),
    _plain("ledger_charge", "balance", "Операция: оплата с баланса", "Оплата заказа"),
    _plain("ledger_refund", "balance", "Операция: возврат на баланс", "Возврат за заказ"),
    _plain("ledger_adjustment", "balance", "Операция: ручная правка", "Корректировка"),
    _plain("ledger_reversal", "balance", "Операция: возврат пополнения", "Возврат пополнения"),
    _plain("ledger_dispute_won", "balance", "Операция: спор выигран", "Зачисление после спора"),
    _plain("ledger_referral", "balance", "Бонусы: начисление", "Бонусы за приглашение"),
    _plain("ledger_referral_reversal", "balance", "Бонусы: отмена начисления", "Отмена бонусов"),
    _plain("ledger_referral_restore", "balance", "Бонусы: возврат начисления", "Возврат бонусов"),
    _plain("ledger_spend", "balance", "Бонусы: оплата", "Оплата бонусами"),
    _plain("ledger_spend_release", "balance", "Бонусы: отмена оплаты", "Бонусы вернулись"),
    _plain("ledger_spend_late", "balance", "Бонусы: позднее списание", "Списание бонусов"),
    _plain("ledger_other", "balance", "Операция другого вида", "Операция"),
    _html(
        "topup_prompt",
        "balance",
        "Запрос суммы пополнения",
        "Введите сумму пополнения. Минимум: {min}.",
        "min",
    ),
    _html(
        "topup_stars_max",
        "balance",
        "Наибольшее пополнение звёздами",
        "Звёздами можно пополнить не больше, чем на {amount} за раз.",
        "amount",
    ),
    _html(
        "topup_stars_over",
        "balance",
        "Сумма больше пополнения звёздами",
        "Эта сумма больше, чем можно пополнить звёздами за раз.",
    ),
    _html(
        "topup_disabled",
        "balance",
        "Пополнение выключено",
        "Пополнение сейчас недоступно. Остаток на балансе можно потратить на заказы.",
    ),
    _html("topup_done", "balance", "Баланс пополнен", "Баланс пополнен на {amount}.", "amount"),
    _html(
        "then_pay_failed",
        "balance",
        "Заказ после пополнения не прошёл",
        "Баланс пополнен на {amount}, но заказ не оформлен. Деньги на балансе. Оформите заказ "
        "заново.",
        "amount",
    ),
    # --- promo
    _html("promo_title", "promo", "Заголовок промокода", "Промокод"),
    _html(
        "promo_guide",
        "promo",
        "Как ввести промокод",
        "Отправьте промокод одним сообщением. Он сохранится в вашем аккаунте до использования.",
    ),
    _html(
        "promo_invalid",
        "promo",
        "Неверный формат кода",
        "Введите один код без пробелов, до 40 символов.",
    ),
    _html(
        "promo_pending",
        "promo",
        "Промокод сохранён",
        "Промокод активирован и сохранён. Он будет учтён в подходящем заказе. Новый код заменит "
        "текущий.",
    ),
    _html(
        "promo_replaced",
        "promo",
        "Прежний промокод заменён",
        "Промокод {code} заменён новым.",
        "code",
    ),
    _html(
        "promo_replace_hint",
        "promo",
        "Как заменить промокод",
        "Чтобы заменить его, отправьте новый код одним сообщением.",
    ),
    _html("promo_unavailable", "promo", "Промокод недоступен", "Промокод сейчас недоступен."),
    _html("promo_code", "promo", "Строка кода", "Код"),
    _html("promo_reward", "promo", "Строка награды", "Награда"),
    _plain("promo_reward_percent", "promo", "Награда: скидка в %", "Скидка {percent}%", "percent"),
    _plain("promo_reward_fixed", "promo", "Награда: скидка в рублях", "Скидка {amount}", "amount"),
    _plain("promo_reward_days", "promo", "Награда: дни", "Бесплатный доступ: {days}", "days"),
    _button("button_promo_claim", "promo", "Кнопка бесплатных дней", "Получить доступ"),
    _button("button_open_catalog", "promo", "Кнопка каталога", "Открыть каталог"),
    _html(
        "promo_choose_subscription",
        "promo",
        "Выбор подписки",
        "Выберите подписку, к которой добавить бесплатные дни.",
    ),
    _html(
        "promo_new_subscription",
        "promo",
        "Новая подписка по промокоду",
        "Новая подписка по тарифу промокода",
    ),
    _html(
        "promo_claim_confirm",
        "promo",
        "Подтверждение бесплатных дней",
        "{reward}\nПодписка: {subscription}\nТариф и оплаченные устройства действующей подписки "
        "сохраняются.",
        "reward",
        "subscription",
    ),
    _button("button_confirm", "promo", "Кнопка подтверждения", "Подтвердить"),
    _html(
        "promo_claimed",
        "promo",
        "Промокод использован",
        "Промокод использован. Бесплатные дни сохранены; доступ подключается. Повторно "
        "активировать код не нужно.",
    ),
    _button("button_activate_promo", "promo", "Кнопка из FAQ", "Активировать промокод"),
    # --- help: FAQ and «О проекте»
    _html("faq_title", "help", "Заголовок FAQ", "FAQ"),
    _html(
        "faq_intro",
        "help",
        "Текст FAQ",
        "Документы, поддержка и ответы на частые вопросы. Выберите тему.",
        "brand",
    ),
    _button("faq_purchase_title", "help", "Тема «Покупка на сайте»", "Покупка на сайте"),
    _html(
        "faq_purchase",
        "help",
        "Ответ «Покупка на сайте»",
        "На сайте войдите в аккаунт, выберите тариф и срок, затем проверьте сумму перед оплатой. "
        "Подписки и платежи общие для сайта и бота.",
    ),
    _button("faq_recurring_title", "help", "Тема «Автопродление»", "Автопродление"),
    _html(
        "faq_recurring",
        "help",
        "Ответ «Автопродление»",
        "Автопродление доступно только при отдельном банковском согласии и разрешении платёжного "
        "провайдера. {period_discounts} Дополнительные устройства оплачиваются отдельно без "
        "скидки. Существующее автопродление можно отключить в подписке.",
        "period_discounts",
    ),
    _button("faq_one_click_title", "help", "Тема «Оплата в один клик»", "Оплата в один клик"),
    _html(
        "faq_one_click",
        "help",
        "Ответ «Оплата в один клик»",
        "Для привязанного банковского способа нужна хотя бы одна покупка с отдельным согласием на "
        "автопродление и поддержка такой возможности банком и провайдером. Согласие относится к "
        "выбранной подписке. Оплата в один клик для всего аккаунта сейчас недоступна; покупка сама "
        "по себе её не включает. Для разовой оплаты откройте заказ и используйте предложенный "
        "провайдером способ.",
    ),
    _button("faq_promos_title", "help", "Тема «Промокоды и скидки»", "Промокоды и скидки"),
    _html(
        "faq_promos",
        "help",
        "Ответ «Промокоды и скидки»",
        "Активируйте промокод кнопкой «Промокод» в главном меню. Он учитывается в текущем платеже "
        "по своим условиям, итоговая скидка показана перед оплатой. {period_discounts}",
        "period_discounts",
    ),
    _button("faq_referrals_title", "help", "Тема «Реферальная программа»", "Реферальная программа"),
    _html(
        "faq_referrals",
        "help",
        "Ответ «Реферальная программа»",
        "В разделе «Бонусы» и профиле находится личная ссылка приглашения, баланс и начисления. "
        "{referral_terms} Точные условия и применение бонусов показаны перед оплатой.",
        "referral_terms",
    ),
    _html(
        "faq_period_discounts",
        "help",
        "Скидки за срок в ответах",
        "Скидки за срок на тариф: {discounts}.",
        "discounts",
    ),
    _plain(
        "faq_period_discount",
        "help",
        "Скидка за срок в списке",
        "{n} мес.: {percent}%",
        "n",
        "percent",
    ),
    _html(
        "faq_period_discounts_none",
        "help",
        "Скидки за срок не заданы",
        "Текущие скидки за срок показаны перед оплатой.",
    ),
    _html(
        "faq_referral_terms",
        "help",
        "Условия вознаграждения",
        "Вознаграждение — {percent}% подтверждённых внешних платежей приглашённых за сервис после "
        "скидок и бонусов, без транзитной комиссии.",
        "percent",
    ),
    _html(
        "faq_referral_terms_none",
        "help",
        "Условия вознаграждения не заданы",
        "Условия вознаграждения уточняются владельцем сервиса.",
    ),
    _button("button_about", "help", "Кнопка «О проекте»", "О проекте"),
    _html("about_title", "help", "Заголовок «О проекте»", "О проекте"),
    _html("about", "help", "Текст «О проекте»; пустой скрывает раздел", "", "brand"),
    # --- support (spec 8.7)
    _html("support_title", "support", "Заголовок поддержки", "Поддержка"),
    _html(
        "support_intro",
        "support",
        "Текст поддержки",
        "Напишите вопрос одним сообщением. Можно приложить фото или файл. Ответ придёт сюда.",
        "brand",
    ),
    _html(
        "support_text", "support", "Свой текст поддержки в FAQ; пустой скрывает тему", "", "brand"
    ),
    _button("button_support_write", "support", "Кнопка обращения", "Написать в поддержку"),
    _button("button_support_extra", "support", "Кнопка доп. контакта", "Другой способ связи"),
    _button("button_ticket_reply", "support", "Кнопка ответа", "Ответить"),
    _html(
        "ticket_opened",
        "support",
        "Обращение принято",
        "Обращение #{n} принято, ответ придёт сюда.",
        "n",
    ),
    _html(
        "ticket_message_added",
        "support",
        "Сообщение добавлено",
        "Сообщение добавлено в обращение #{n}.",
        "n",
    ),
    _html(
        "ticket_answer",
        "support",
        "Ответ поддержки",
        "Ответ по обращению #{n}:",
        "n",
    ),
    _html(
        "ticket_closed",
        "support",
        "Обращение закрыто",
        "Обращение #{n} закрыто. Если вопрос остался, напишите снова.",
        "n",
    ),
    _html(
        "ticket_rate_limited",
        "support",
        "Слишком много сообщений",
        "Сообщений слишком много. Подождите немного и напишите снова.",
    ),
    _html(
        "support_ticket_open",
        "support",
        "Обращение ждёт ответа",
        "Обращение #{n} ждёт ответа. Новое сообщение попадёт в него.",
        "n",
    ),
    _html(
        "support_ticket_answered",
        "support",
        "По обращению есть ответ",
        "По обращению #{n} есть ответ. Новое сообщение попадёт в него.",
        "n",
    ),
    _html(
        "support_unsupported",
        "support",
        "Неподходящее сообщение",
        "Пришлите текст, фото или файл. Подпись к фото и файлу необязательна.",
    ),
    _html(
        "support_too_long",
        "support",
        "Слишком длинное сообщение",
        "Сообщение длиннее {limit} символов. Сократите его или разделите на части.",
        "limit",
    ),
    _html(
        "paysupport",
        "support",
        "Ответ на /paysupport",
        "Чтобы вернуть оплату, напишите сюда. Укажите дату и сумму платежа. Условия описаны "
        'в разделе <a href="{link}">«Возвраты»</a> пользовательского соглашения.',
        "link",
        "brand",
        required=("link",),
    ),
    _html(
        "paysupport_no_documents",
        "support",
        "/paysupport без документов",
        "Чтобы вернуть оплату, напишите в поддержку. Укажите дату и сумму платежа.",
    ),
    _html(
        "paysupport_stars",
        "support",
        "/paysupport: звёзды",
        "Оплату звёздами возвращаем звёздами на ваш счёт в Telegram.",
    ),
    # --- claim of an imported subscription (spec 4.10)
    _button("button_claim", "claim", "Кнопка привязки", "Привязать старую подписку"),
    _html(
        "claim_prompt",
        "claim",
        "Как привязать старую подписку",
        "Пришлите ссылку на старую подписку одним сообщением. Мы найдём подписку и перенесём её "
        "сюда.",
        "brand",
    ),
    _html(
        "claim_done",
        "claim",
        "Подписка привязана",
        "Подписка #{n} привязана. Новую ссылку пришлём сюда, когда она будет готова.",
        "n",
    ),
    _html(
        "claim_not_found",
        "claim",
        "Подписка не найдена",
        "Подписку по этой ссылке не нашли. Проверьте ссылку и пришлите её ещё раз.",
    ),
    _html(
        "claim_limit",
        "claim",
        "Попытки закончились",
        "Попытки на сегодня закончились. Попробуйте завтра.",
    ),
    # --- reminders (spec 7.5)
    _html("reminder_title", "reminders", "Заголовок напоминания", "Срок подписки заканчивается"),
    _html(
        "reminder_body",
        "reminders",
        "Текст напоминания",
        "Тариф: {product}\n\nПродлите подписку до {expires_at}, чтобы не потерять доступ к VPN.",
        "product",
        "expires_at",
        "days_left",
        "n",
    ),
    _html(
        "reminder_discount",
        "reminders",
        "Скидка на продление",
        "Сейчас скидка на продление: {percent}%.",
        "percent",
    ),
    _html(
        "reminder_price",
        "reminders",
        "Цена продления",
        "Продление на {days}: {amount}.",
        "days",
        "amount",
    ),
    _html(
        "reminder_price_discounted",
        "reminders",
        "Цена продления со скидкой",
        "Продление на {days}: {amount} со скидкой.",
        "days",
        "amount",
    ),
    _html(
        "reminder_expired_title", "reminders", "Заголовок после окончания", "Подписка завершилась"
    ),
    _html(
        "reminder_expired_body",
        "reminders",
        "Текст после окончания",
        "Тариф: {product}\n\nСрок подписки закончился {expires_at}. Продлите подписку, чтобы "
        "снова подключиться к VPN.",
        "product",
        "expires_at",
        "n",
    ),
    _html(
        "reminder_cleanup",
        "reminders",
        "Удаление из панели",
        "Через {days} после окончания срока VPN-подписка будет удалена из панели. Аккаунт и "
        "история платежей сохранятся.",
        "days",
    ),
    # --- account: standalone cabinet login and linking
    _html("link_title", "account", "Заголовок связи аккаунтов", "Связывание аккаунтов"),
    _html(
        "link_guide",
        "account",
        "Как связать аккаунты",
        "Чтобы связать аккаунты, откройте профиль в кабинете и запросите одноразовое "
        "подтверждение. Подтвердите здесь полученный код. Совпадение имени или email не связывает "
        "аккаунты автоматически.\n\nОтправьте: /link полученное-подтверждение",
    ),
    _html(
        "link_blocked",
        "account",
        "Связь недоступна",
        "Связывание пока недоступно: сервис проверки обоих аккаунтов не подключён. Ваши подписки "
        "сохранены.",
    ),
    _html("link_confirm_title", "account", "Подтверждение связи", "Объединить аккаунты?"),
    _html(
        "link_confirm_body",
        "account",
        "Текст подтверждения связи",
        "Вы подтверждаете привязку этого Telegram к аккаунту, в котором запросили код. Все "
        "подписки и покупки сохранятся. Старые сеансы входа будут завершены. Код одноразовый, "
        "действует 5 минут.",
    ),
    _button("button_link_confirm", "account", "Кнопка объединения", "Объединить аккаунты"),
    _html("linked_title", "account", "Аккаунты связаны", "Аккаунты связаны"),
    _html(
        "linked_body",
        "account",
        "Текст после связи",
        "Профиль обновлён. Подписки доступны из обоих интерфейсов.",
    ),
    _html(
        "web_login_prompt",
        "account",
        "Запрос входа в кабинет",
        "Запрошен вход в кабинет {brand}.\n\nКод на сайте: {code}\nСверьте код с тем, что "
        "показан в браузере. Если они совпадают, подтвердите вход. Если вы не запускали вход — "
        "ничего не нажимайте.",
        "code",
        "brand",
    ),
    _button("button_web_login", "account", "Кнопка входа", "Подтвердить вход"),
    _plain("web_login_done_alert", "account", "Вход подтверждён: всплывающее", "Вход подтверждён"),
    _html(
        "web_login_done",
        "account",
        "Вход подтверждён",
        "Вход подтверждён. Вернитесь в браузер — кабинет откроется автоматически.",
    ),
    _html(
        "web_login_unavailable",
        "account",
        "Вход недоступен",
        "Вход в кабинет временно недоступен. Попробуйте позже.",
    ),
    _html(
        "web_login_expired",
        "account",
        "Запрос входа истёк",
        "Запрос входа истёк. Вернитесь на сайт и создайте новый.",
    ),
    _plain(
        "web_login_failed",
        "account",
        "Вход не подтверждён",
        "Не удалось подтвердить вход. Попробуйте ещё раз.",
    ),
    _plain(
        "web_login_stale",
        "account",
        "Запрос уже обработан",
        "Запрос уже подтверждён или истёк. Создайте новый.",
    ),
    _button("button_cabinet", "account", "Кнопка кабинета", "Кабинет"),
    _button("button_open_cabinet", "account", "Кнопка открытия кабинета", "Открыть кабинет"),
    # --- errors and service messages
    _html("error_title", "errors", "Заголовок ошибки", "Действие не выполнено"),
    _html(
        "error",
        "errors",
        "Текст ошибки",
        "Не удалось выполнить действие. Попробуйте позже или откройте главное меню.",
    ),
    _html("stale_title", "errors", "Заголовок устаревшего меню", "Меню обновлено"),
    _html(
        "stale",
        "errors",
        "Устаревшее меню",
        "Меню устарело. Откройте актуальное меню и повторите действие.",
    ),
    _plain("foreign", "errors", "Чужое меню", "Это меню открыто другим аккаунтом."),
    _html("not_found_title", "errors", "Страница не найдена", "Страница не найдена"),
)

TEXTS: Mapping[str, Text] = MappingProxyType({text.key: text for text in _CATALOG})

# Text settings of current installations (web panel «Тексты бота», ``site:messages``) and the
# catalog key each one becomes in stage 2 (plan 5.1). The old values are plain text: escape them
# with ``html_escape`` when moving them into overrides.
OLD_SETTING_KEYS: Mapping[str, str] = MappingProxyType(
    {
        "bot_welcome_message": "welcome",
        "bot_legal_message": "legal_body",
        "bot_faq_intro": "faq_intro",
        "faq_purchase": "faq_purchase",
        "faq_recurring": "faq_recurring",
        "faq_one_click": "faq_one_click",
        "faq_promos": "faq_promos",
        "faq_referrals": "faq_referrals",
        "about_text": "about",
        "support_text": "support_text",
    }
)

_NAME = re.compile(r"[a-z][a-z0-9_]*")
_FORMATTER = string.Formatter()


def _russian_list(names) -> str:
    return ", ".join("{" + name + "}" for name in names) or "нет"


def placeholders_in(template: str, *, key: str = "") -> tuple[str, ...]:
    """Placeholder names used in ``template``, in order. Raises ``TextError`` on bad syntax."""
    try:
        parts = list(_FORMATTER.parse(template))
    except ValueError:
        raise TextError(
            key,
            "фигурная скобка без пары. Подстановка пишется как {brand}, а сама скобка дважды: "
            "{{ или }}.",
        ) from None
    names = []
    for _literal, field, spec, conversion in parts:
        if field is None:
            continue
        if not _NAME.fullmatch(field) or spec or conversion:
            shown = (
                "{"
                + field
                + (f"!{conversion}" if conversion else "")
                + (f":{spec}" if spec else "")
            )
            shown += "}"
            raise TextError(
                key,
                f"подстановка {shown} записана неверно. Пишите только имя в скобках, например "
                "{brand}.",
            )
        names.append(field)
    return tuple(names)


# Telegram Bot API HTML: allowed tags and their attributes as {name: (required, value check)}.
_HREF = re.compile(r"(https?|tg)://\S+|\{[a-z][a-z0-9_]*\}")
_TAGS = {
    "b": {},
    "strong": {},
    "i": {},
    "em": {},
    "u": {},
    "ins": {},
    "s": {},
    "strike": {},
    "del": {},
    "tg-spoiler": {},
    "span": {"class": (True, re.compile(r"tg-spoiler"))},
    "a": {"href": (True, _HREF)},
    "tg-emoji": {"emoji-id": (True, re.compile(r"[0-9]+"))},
    "code": {"class": (False, re.compile(r"language-[A-Za-z0-9_+#-]+"))},
    "pre": {},
    "blockquote": {},
}
_ENTITIES = {"lt", "gt", "amp", "quot"}


class _TelegramHtml(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.stack = []
        self.problem = None

    def fail(self, message):
        if self.problem is None:
            self.problem = message

    def handle_starttag(self, tag, attrs):
        if tag not in _TAGS:
            return self.fail(f"тег <{tag}> Telegram не поддерживает.")
        allowed = _TAGS[tag]
        source = self.get_starttag_text() or ""
        values = {}
        for name, value in attrs:
            if name not in allowed or name in values:
                return self.fail(f"у тега <{tag}> не может быть атрибута {name}.")
            if value is None or not re.search(rf"\s{re.escape(name)}\s*=\s*[\"']", source):
                return self.fail(f"значение атрибута {name} у тега <{tag}> возьмите в кавычки.")
            values[name] = value
        for name, (required, check) in allowed.items():
            if name not in values:
                if required:
                    return self.fail(f"у тега <{tag}> нет нужного атрибута {name}.")
            elif not check.fullmatch(values[name]):
                if name == "href":
                    return self.fail(
                        "ссылка в <a href> должна начинаться с https://, http:// или tg:// "
                        "либо быть подстановкой, например {link}."
                    )
                return self.fail(f"у тега <{tag}> неверное значение атрибута {name}.")
        self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.fail(f"тег <{tag}/> Telegram не поддерживает.")

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            return self.fail(f"закрывающий тег </{tag}> без пары.")
        self.stack.pop()

    def handle_entityref(self, name):
        if name not in _ENTITIES:
            self.fail(f"&{name}; Telegram не поддерживает. Используйте &lt; &gt; &amp; &quot;.")

    def handle_data(self, data):
        if "<" in data or ">" in data or "&" in data:
            self.fail("знаки <, > и & пишите как &lt; &gt; &amp;.")

    def handle_comment(self, data):
        self.fail("комментарии в тексте Telegram не поддерживает.")

    def handle_decl(self, decl):
        self.fail("объявления в тексте Telegram не поддерживает.")

    def unknown_decl(self, data):
        self.fail("объявления в тексте Telegram не поддерживает.")

    def handle_pi(self, data):
        self.fail("инструкции в тексте Telegram не поддерживает.")


def _html_problem(template: str) -> str | None:
    parser = _TelegramHtml()
    parser.feed(template)
    parser.close()
    if parser.problem is None and parser.rawdata:
        parser.problem = "знаки <, > и & пишите как &lt; &gt; &amp;."
    if parser.problem is None and parser.stack:
        parser.problem = f"тег <{parser.stack[-1]}> не закрыт."
    return parser.problem


def validate_override(key: str, template: str) -> str:
    """Check a tenant text for ``key``; return it or raise ``TextError`` in Russian."""
    text = TEXTS.get(key)
    if text is None:
        raise TextError(key, "такого текста нет.")
    if not isinstance(template, str) or not template.strip():
        raise TextError(key, "текст пустой. Чтобы вернуть текст по умолчанию, удалите свой.")
    if len(template) > text.limit:
        raise TextError(key, f"текст длиннее {text.limit} символов.")
    if text.plain and "\n" in template:
        raise TextError(key, "здесь текст в одну строку.")
    used = placeholders_in(template, key=key)
    unknown = [name for name in dict.fromkeys(used) if name not in text.placeholders]
    if unknown:
        raise TextError(
            key,
            f"подстановка {_russian_list(unknown)} здесь недоступна. Можно: "
            f"{_russian_list(text.placeholders)}.",
        )
    missing = [name for name in text.required if name not in used]
    if missing:
        raise TextError(key, f"в тексте нужна подстановка {_russian_list(missing)}.")
    if not text.plain:
        problem = _html_problem(template)
        if problem:
            raise TextError(key, problem)
    return template


def override_errors(overrides: Mapping[str, str]) -> dict[str, str]:
    """Russian error per key for the form; an empty dict means every override is valid."""
    errors = {}
    for key, template in overrides.items():
        try:
            validate_override(key, template)
        except TextError as error:
            errors[key] = error.message
    return errors


def html_escape(value) -> str:
    """Escape a value for Telegram HTML, attribute values included."""
    return html.escape(str(value), quote=True)


def render(key: str, params: Mapping[str, object] | None = None, overrides=None) -> str:
    """Render ``key`` with ``params``, preferring the tenant override from ``overrides``.

    Every declared placeholder must be in ``params`` and nothing else may be: a mismatch is a
    programming error. An override that no longer validates (for example after a schema update)
    is logged and replaced by the default, so a stale setting never breaks a screen.
    """
    text = TEXTS.get(key)
    if text is None:
        raise TextError(key, "такого текста нет.")
    params = dict(params or {})
    extra = sorted(set(params) - set(text.placeholders))
    absent = [name for name in text.placeholders if name not in params]
    if extra or absent:
        raise TextError(key, f"подстановки не совпадают: лишние {extra}, нет {absent}.")
    template = text.default
    override = (overrides or {}).get(key)
    if override is not None:
        try:
            template = validate_override(key, override)
        except TextError as error:
            _log.warning("text override %s ignored: %s", key, error.message)
    result = _substitute(template, params, text.plain)
    if text.fit and len(result) > text.limit:
        # Shorten the fitted value with an ellipsis; plain texts only, so lengths are exact.
        value = str(params[text.fit])
        count = max(placeholders_in(template).count(text.fit), 1)
        room = (text.limit - len(_substitute(template, {**params, text.fit: ""}, True))) // count
        params[text.fit] = value[: room - 1] + "…" if room > 1 else ""
        result = _substitute(template, params, text.plain)[: text.limit]
    return result


def _substitute(template, params, plain):
    out = []
    for literal, field, _spec, _conversion in _FORMATTER.parse(template):
        out.append(literal)
        if field is not None:
            value = params[field]
            out.append(str(value) if plain or isinstance(value, Html) else html_escape(value))
    return "".join(out)


def form_fields() -> list[dict]:
    """Keys for the cabinet and standalone settings form, grouped by screen in catalog order."""
    fields = []
    for screen, screen_title in SCREENS.items():
        for text in _CATALOG:
            if text.screen != screen:
                continue
            fields.append(
                {
                    "key": text.key,
                    "screen": screen,
                    "screen_title": screen_title,
                    "title": text.title,
                    "default": text.default,
                    "html": not text.plain,
                    "max_length": text.limit,
                    "placeholders": [
                        {"name": name, "description": PLACEHOLDERS[name].description}
                        for name in text.placeholders
                    ],
                    "required": list(text.required),
                }
            )
    return fields


def _check_catalog():
    # Import-time guard: a broken default would break every screen that uses it.
    assert len(TEXTS) == len(_CATALOG), "duplicate text keys"
    for text in _CATALOG:
        assert text.screen in SCREENS, text.key
        assert all(name in PLACEHOLDERS for name in text.placeholders), text.key
        assert set(text.required) <= set(text.placeholders), text.key
        assert text.fit is None or text.plain and text.fit in text.placeholders, text.key
        if text.default:
            validate_override(text.key, text.default)


_check_catalog()


class Texts:
    """The text catalog with the shop's overrides (spec 8.4).

    `texts("key", n=1)` renders a text; the placeholder `brand` is filled from the settings
    when the call does not pass it.
    """

    def __init__(self, overrides: Mapping[str, str], defaults: Mapping[str, object]):
        self.overrides = overrides
        self._defaults = defaults

    def __call__(self, key: str, **params: object) -> str:
        text = TEXTS.get(key)
        if text is not None:
            for name in text.placeholders:
                if name not in params and name in self._defaults:
                    params[name] = self._defaults[name]
        return render(key, params, self.overrides)
