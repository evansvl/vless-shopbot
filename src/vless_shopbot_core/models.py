"""Модели, которыми ядро обменивается с портами (план 3.2, spec 8.5).

Все модели frozen dataclass без логики хранения. Правила для всех:

- деньги в копейках, целым числом, поле с суффиксом `_kop`; звёзды Telegram целым числом,
  поле с суффиксом `_stars`; проценты `Decimal` или `int`, как в настройках;
- время только с часовым поясом (aware `datetime`), часы ядра отдают UTC;
- id записей это строки: в standalone число или uuid из своей БД, в hosted uuid платформы;
  Telegram ID это `int`.

Базовый класс `_Model` проверяет первые два правила при создании, чтобы ошибка реализации порта
всплывала сразу, а не в расчёте денег.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .settings import ShopSettings

# Что покупается: новая подписка, продление, смена тарифа, докупка устройств (план 3.2).
Purpose = Literal["new", "renew", "change", "extra_devices"]
# Способ оплаты платежа (spec 3.3 payments.method).
PayMethod = Literal["merchant", "stars", "bonus", "balance"]
# Что оплачено (spec 3.3 payments.kind).
PaymentKind = Literal["purchase", "renewal", "upgrade", "devices", "topup"]
# Что даёт расчёт: вид платежа или понижение тарифа, которое проходит без оплаты (spec 4.4).
QuoteKind = Literal["purchase", "renewal", "upgrade", "downgrade", "devices"]
PaymentStatus = Literal["pending", "succeeded", "cancelled", "failed", "refunded", "charged_back"]
# Итог «Проверить оплату» (spec 4.5): checking значит проверка поставлена, итог придёт через Outbox.
CheckStatus = Literal["checking", "unpaid", "paid", "expired", "cancelled", "failed"]
# Возможности реализации: экран без возможности не показывается (план 3.2).
Capability = Literal["promos", "referrals", "bonuses", "extra_devices", "tariff_change", "claim"]
CAPABILITIES: tuple[str, ...] = (
    "promos",
    "referrals",
    "bonuses",
    "extra_devices",
    "tariff_change",
    "claim",
)
LegalKind = Literal["terms", "policy"]
# Способы вывода реферального вознаграждения (spec 4.14).
PayoutMethod = Literal["sbp", "card", "usdt_trc20", "ton"]
WithdrawalStatus = Literal["pending", "paid", "rejected", "cancelled"]
WithdrawalFlag = Literal["self_invite", "shared_payer", "refunded_referrals", "young_referrals"]
TicketStatus = Literal["open", "answered", "closed"]
# Журналы: основной баланс (spec 4.13) и бонусы (spec 3.3 bonus_ledger) в «Истории операций».
LedgerAccount = Literal["balance", "bonus"]
BalanceEntryKind = Literal["topup", "charge", "refund", "adjustment", "reversal", "dispute_won"]
BonusEntryKind = Literal[
    "referral", "referral_reversal", "referral_restore", "spend", "spend_release", "spend_late"
]
JobKind = Literal["payment_check", "stars_scan", "stars_refund"]
# Outcome of removing devices: done in the panel, queued for the panel, or held for the owner's
# review (row 3.3: hosted calls the panel, standalone queues the engine's revoke job).
DeviceRemoval = Literal["done", "pending", "review"]
# A subscription held for deletion from the panel (row 3.8, spec 8.5): the engine's phases, and
# "archived" once the panel user is gone. "none": not held.
Retention = Literal["none", "pending", "in_flight", "review", "archived"]
# The newest «Сбросить ссылку» of a subscription: still running, or stopped for the owner.
Rotation = Literal["none", "pending", "review"]


def _is_money_field(name: str) -> bool:
    return name.endswith("_kop") or name.endswith("_stars")


@dataclass(frozen=True)
class _Model:
    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if _is_money_field(item.name):
                if value is not None and (type(value) is not int):
                    raise TypeError(
                        f"{type(self).__name__}.{item.name}: нужно целое число, а не {value!r}"
                    )
            elif isinstance(value, datetime) and value.tzinfo is None:
                raise ValueError(f"{type(self).__name__}.{item.name}: время без часового пояса")


# Общие


@dataclass(frozen=True)
class ShopScope(_Model):
    """Чей магазин обслуживает вызов; ядро передаёт его в порты и не разбирает (план 3.2, 10.6)."""

    shop_id: str  # чьи данные: standalone application_instance; hosted bots.id (данные у бота)
    bot_id: str  # standalone "shop"; hosted bots.id
    bot_code: str  # ID бота из 6 символов: имя и тег пользователя в панели (spec 5.4)
    tg_bot_id: int


@dataclass(frozen=True)
class BotHandle(_Model):
    """Бот hosted-процесса: токен, область данных и можно ли обрабатывать его обновления (план 3.2)."""

    scope: ShopScope
    token: str = field(repr=False)
    active: bool


@dataclass(frozen=True)
class FieldError(_Model):
    """Ошибка одного поля настроек или формы: путь, код и текст по-русски (план 5.2, 5.6)."""

    path: str
    code: str
    message: str


@dataclass(frozen=True)
class LoadedSettings(_Model):
    """Settings as `SettingsSource.load` gives them (plan 7.2, spec 8.4).

    A stored value that no longer passes the schema is kept in storage untouched; `settings`
    holds the default for it, and `warnings` names the field, so the owner sees what to fix.
    """

    settings: ShopSettings
    warnings: tuple[FieldError, ...] = ()


@dataclass(frozen=True)
class MessageRef(_Model):
    """Сообщение в чате, которое воркер потом правит, например «Готовлю ссылку» (spec 4.5)."""

    chat_id: int
    message_id: int


COPY_TEXT_LIMIT = 256
"""Longest text of a Bot API CopyTextButton."""


@dataclass(frozen=True)
class Button(_Model):
    """Инлайн-кнопка исходящего сообщения: ровно одно из `callback_data`, `url` и `copy_text` (план 3.4)."""

    text: str
    callback_data: str | None = None
    url: str | None = None
    style: Literal["primary", "success", "danger"] | None = None
    copy_text: str | None = None  # Bot API CopyTextButton: the text the button copies (row 3.11)

    def __post_init__(self) -> None:
        super().__post_init__()
        if sum(value is not None for value in (self.callback_data, self.url, self.copy_text)) != 1:
            raise ValueError("У кнопки должно быть ровно одно из callback_data, url и copy_text")
        if self.copy_text is not None and not 1 <= len(self.copy_text) <= COPY_TEXT_LIMIT:
            raise ValueError(f"copy_text должен быть от 1 до {COPY_TEXT_LIMIT} символов")


@dataclass(frozen=True)
class Outgoing(_Model):
    """Сообщение не в ответ на обновление, отрендеренное ядром (план 3.4, `render`)."""

    text: str  # Telegram HTML
    buttons: tuple[tuple[Button, ...], ...] = ()
    disable_preview: bool = True


@dataclass(frozen=True)
class OwnerEvent(_Model):
    """Событие для владельца бота: заявка на вывод, обращение, очередь операций (spec 2.6, 4.14, 8.7)."""

    kind: str  # withdrawal_requested, withdrawal_cancelled, support_ticket, support_message,
    # operations_attention
    subject_id: str
    details: tuple[tuple[str, str], ...] = ()  # подпись и значение, как в OperationRecord


@dataclass(frozen=True)
class JobRequest(_Model):
    """Отложенная проверка платежа или звёзд (план 3.2 `Jobs`, spec 4.5).

    `fact` есть у задачи, которая хранит то, что Telegram уже сделал, а порт не принял:
    `stars_scan` с `successful_payment` (записать через `Payments.settle`) и `stars_refund`
    с `refunded_payment` (`Payments.mark_refunded` по `fact.tg_charge_id`). `payer` это
    Telegram id плательщика. Задачи с разными списаниями (`fact.tg_charge_id`) разные.
    """

    kind: JobKind
    payment_id: str
    run_at: datetime
    fact: PaymentFact | None = None
    payer: int | None = None


# Пользователь и документы


@dataclass(frozen=True)
class TgUser(_Model):
    """Отправитель обновления без типов aiogram: ядро собирает его из `Update` (план 3.2)."""

    id: int
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    language_code: str | None = None


@dataclass(frozen=True)
class Customer(_Model):
    """Пользователь бота (spec 3.3 bot_users): в каждом боте свой."""

    id: str
    tg_user_id: int | None
    ref_code: str
    started_at: datetime
    username: str | None = None
    first_name: str | None = None
    language_code: str | None = None
    email: str | None = None  # почта для чека (spec 8.3)
    referred_by_id: str | None = None
    terms_accepted_at: datetime | None = None
    # Принятые редакции: по ним `consent` решает, спрашивать ли условия снова (spec 8.6).
    accepted_terms: LegalEdition | None = None
    accepted_policy: LegalEdition | None = None
    trial_used_at: datetime | None = None
    banned_at: datetime | None = None

    @property
    def banned(self) -> bool:
        return self.banned_at is not None


@dataclass(frozen=True)
class LegalEdition(_Model):
    """Редакция документа бота без адреса: её принимает пользователь и фиксирует счёт (spec 8.6)."""

    id: str
    kind: LegalKind
    version: int  # номер редакции бота, он в адресе /v{N}
    # Повторное согласие нужно при другой версии шаблона или другом conditions_hash (spec 8.6).
    # None у версии шаблона: свои тексты текущей установки standalone (план 10.7, п. 5).
    template_version: int | None
    conditions_hash: str


@dataclass(frozen=True)
class LegalDocument(LegalEdition):
    """Текущая редакция документа бота с адресом (spec 3.3 legal_documents, 8.6)."""

    url: str
    effective_at: datetime


@dataclass(frozen=True)
class LegalSet(_Model):
    """Соглашение и политика бота; возвраты это раздел соглашения с якорем `refund` (spec 8.6)."""

    terms: LegalDocument
    policy: LegalDocument

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.terms.kind != "terms" or self.policy.kind != "policy":
            raise ValueError("LegalSet: виды документов перепутаны")

    @property
    def refund_url(self) -> str:
        return self.terms.url.split("#", 1)[0] + "#refund"


@dataclass(frozen=True)
class SalesStatus(_Model):
    """Можно ли продавать сейчас (spec 4.4, 8.5): ответ витрины, правила считает реализация."""

    can_sell_new: bool
    can_renew: bool
    merchant_ok: bool
    stars_ok: bool
    reasons: tuple[
        str, ...
    ] = ()  # коды причин для текста и журнала: no_brand, no_node, team_inactive


# Каталог и расчёт


@dataclass(frozen=True)
class DeviceTerms(_Model):
    """Устройства тарифа (spec 3.3 tenant_plans): 0 базовых значит без лимита."""

    included: int = 0
    extra_price_kop: int | None = None  # за одно сверх базовых за множитель 1; None: не продаются
    max_devices: int | None = None  # потолок вместе с базовыми; None: общий предел 100

    @property
    def unlimited(self) -> bool:
        return self.included == 0


@dataclass(frozen=True)
class TariffOption(_Model):
    """Период тарифа, который можно купить; `id` идёт в `QuoteRequest.option_id` (spec 3.3)."""

    id: str
    days: int
    months: int  # множитель цены
    discount_percent: int = 0
    price_kop: int | None = None  # цена периода с базовыми устройствами до промокодов и бонусов
    price_stars: int | None = None


@dataclass(frozen=True)
class TariffGroup(_Model):
    """Тариф бота с его периодами, в порядке кнопок (план 3.2, spec 3.3 tenant_plans)."""

    id: str
    title: str
    options: tuple[TariffOption, ...]
    devices: DeviceTerms = DeviceTerms()
    description: str | None = None
    tier_level: int = 0


@dataclass(frozen=True)
class TrialOffer(_Model):
    """Пробный период, если он доступен пользователю (план 3.3, spec 4.4)."""

    days: int
    device_limit: int = 0
    tariff_id: str | None = None


@dataclass(frozen=True)
class QuoteRequest(_Model):
    """Входные данные расчёта перед оплатой (план 3.2, spec 8.5)."""

    purpose: Purpose
    option_id: str | None = None  # период тарифа: только у new и renew
    tariff_id: str | None = None  # новый тариф у change; у new и renew можно не передавать
    subscription_id: str | None = None  # у renew, change и extra_devices
    # extra_devices: how many are bought; otherwise how many above the included ones. None keeps
    # the subscription's current extra devices (renew; 0 on new): fewer only by explicit choice.
    extra_devices: int | None = None
    use_bonus: bool = False
    method: PayMethod | None = None
    # Merchant link method from MerchantGateway.methods: the quote is bound to it and gets its
    # discount; only with method merchant (spec 4.5). None: the implementation's first method.
    merchant_method: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.merchant_method is not None and self.method != "merchant":
            raise ValueError("QuoteRequest: merchant_method только у оплаты по ссылке (merchant)")
        has_period = self.purpose in ("new", "renew")
        if has_period != (self.option_id is not None):
            raise ValueError(
                "QuoteRequest: период выбирается только у new и renew, и там он обязателен"
            )
        if (self.purpose == "new") != (self.subscription_id is None):
            raise ValueError("QuoteRequest: подписка нужна всем целям, кроме new")
        if self.purpose == "change" and self.tariff_id is None:
            raise ValueError("QuoteRequest: у change нужен новый тариф")
        if self.extra_devices is None:
            if self.purpose == "extra_devices":
                raise ValueError("QuoteRequest: неверное число доп. устройств")
        elif not 0 <= self.extra_devices <= 99 or (
            self.purpose == "extra_devices" and self.extra_devices < 1
        ):
            raise ValueError("QuoteRequest: неверное число доп. устройств")


@dataclass(frozen=True)
class QuoteLine(_Model):
    """Строка расчёта: что учтено и на сколько; подпись рендерит ядро по `kind` (spec 8.5)."""

    kind: str  # base, devices, period_discount, promo, welcome, bonus, upgrade, devices_midterm, minimum
    amount_kop: int
    detail: str = ""


@dataclass(frozen=True)
class Quote(_Model):
    """Снимок расчёта: итог в рублях и звёздах, срок действия, предупреждения (план 3.2, spec 8.5)."""

    id: str
    request: QuoteRequest
    kind: QuoteKind  # downgrade проходит без оплаты через Payments.redeem (spec 4.4)
    tariff_id: str
    lines: tuple[QuoteLine, ...]
    total_kop: int
    expires_at: datetime
    total_stars: int | None = None  # None: звёздами этот заказ не оплатить
    bonus_kop: int = 0
    grants_days: int = 0  # у upgrade, downgrade и devices 0
    extra_devices: int = 0
    device_limit: int = 0
    warnings: tuple[str, ...] = ()  # device_limit_decreases, no_refund_for_fewer_devices
    # When the subscription ends after the order (spec 4.4: a downgrade recomputes the rest of
    # the term); None: the backend does not know it before payment.
    resulting_expires_at: datetime | None = None


# Подписки


@dataclass(frozen=True)
class Subscription(_Model):
    """Подписка пользователя бота (spec 3.3 subscriptions)."""

    id: str
    seq: int  # «подписка #2»
    status: Literal["active", "expired"]
    is_trial: bool
    started_at: datetime
    expires_at: datetime
    tariff_id: str | None = None
    tariff_title: str | None = None
    device_limit: int = 0  # 0 без лимита
    extra_devices: int = 0
    link_pending: bool = False  # ссылка ещё готовится (spec 8.5)
    name: str | None = None  # own name (standalone v5_subscriptions.name); None: «Подписка #N»
    # Held for deletion from the panel, or deleted from it ("archived"), row 3.8. The core reads
    # it fail-closed: any value but "none" hides the link, the devices and every change.
    retention: Retention = "none"
    # «Сбросить ссылку» asked and not finished ("pending") or stopped for the owner ("review");
    # any value but "none" hides the link and the destructive actions (row 3.8).
    rotation: Rotation = "none"


@dataclass(frozen=True)
class ConnectionInfo(_Model):
    """Ссылка на подписку; `url` None, пока панель её не выдала (spec 4.12, 8.5)."""

    subscription_id: str
    url: str | None


@dataclass(frozen=True)
class Device(_Model):
    """Устройство подписки из панели (spec 5.6, «Устройства»)."""

    hwid: str
    platform: str | None = None
    model: str | None = None
    created_at: datetime | None = None


@dataclass(frozen=True)
class SubscriptionExtras(_Model):
    """What a backend keeps about a subscription beyond spec 3.3, for its card (row 3.3).

    Port `SubscriptionExtrasSource`, optional: standalone reads the panel's last report from the
    engine tables; hosted leaves the port out.
    """

    observed_at: datetime | None = None  # last panel report; None: none yet
    traffic_bytes: int | None = None  # used traffic from that report
    traffic_limit_bytes: int | None = None  # traffic limit from that report; 0 means none


@dataclass(frozen=True)
class ClaimResult(_Model):
    """Итог привязки старой подписки из импорта (spec 4.10), возможность `claim`."""

    status: Literal["claimed", "not_found"]
    subscription: Subscription | None = None
    attempts_left: int = 0


@dataclass(frozen=True)
class ProfileStats(_Model):
    """Цифры профиля: подписки и сколько потрачено (spec 3.3 payments.payer_tg_user_id)."""

    subscriptions: int
    spent_kop: int
    spent_stars: int
    since: datetime


@dataclass(frozen=True)
class Promo(_Model):
    """Промокод пользователя: введённый или применённый (spec 3.3 promo_codes)."""

    code: str
    reward_type: Literal["percent", "fixed", "free_days"]
    audience: Literal["all", "first_purchase", "renewal"] = "all"
    percent: int | None = None
    amount_kop: int | None = None
    reward_days: int | None = None
    ends_at: datetime | None = None
    # free_days: tariff of the subscription the code creates when there is none (spec 3.3, 4.4).
    tariff_id: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.reward_type == "free_days" and (
            not self.reward_days or self.reward_days <= 0 or self.tariff_id is None
        ):
            raise ValueError("Promo: a free_days code needs reward_days > 0 and its tariff_id")
        if self.reward_type == "percent" and not (self.percent and 0 < self.percent <= 100):
            raise ValueError("Promo: a percent code needs a percent from 1 to 100")
        if self.reward_type == "fixed" and not (self.amount_kop and self.amount_kop > 0):
            raise ValueError("Promo: a fixed code needs amount_kop > 0")


# Платежи


@dataclass(frozen=True)
class PaymentRequest(_Model):
    """Счёт по расчёту; `request_key` = "tg:<bot_id>:<update_id>", повтор идемпотентен (план 3.2)."""

    request_key: str
    quote_id: str
    method: Literal["merchant", "stars"]
    merchant_method: str | None = None  # id способа из MerchantGateway.methods
    receipt_email: str | None = None


@dataclass(frozen=True)
class Payment(_Model):
    """Счёт пользователя (spec 3.3 payments); `id` у звёзд это `invoice_payload`."""

    id: str
    kind: PaymentKind
    method: PayMethod
    status: PaymentStatus
    payer_tg_user_id: int | None
    created_at: datetime
    terms: LegalEdition  # редакция соглашения на момент счёта, по ней pre_checkout (spec 8.6)
    amount_kop: int | None = None
    amount_stars: int | None = None
    subscription_id: str | None = None
    quote_id: str | None = None
    confirmation_url: str | None = None
    expires_at: datetime | None = None
    then_pay_quote_id: str | None = (
        None  # только у topup: «Пополнить на N ₽ и оплатить» (spec 4.13)
    )
    # A payment the customer made whose order the backend sent to review (reconciliation,
    # refund review, provisioning or recovery stopped), row 3.8: the order screen promises
    # neither «подключаем VPN» nor a failure.
    review: bool = False


@dataclass(frozen=True)
class PaymentFact(_Model):
    """Подтверждённая оплата: `successful_payment` звёзд или перепроверка у провайдера (spec 4.5)."""

    source: Literal["stars", "merchant"]
    paid_at: datetime
    amount_kop: int | None = None
    amount_stars: int | None = None
    tg_charge_id: str | None = None
    provider_payment_id: str | None = None


@dataclass(frozen=True)
class Settlement(_Model):
    """Итог записи оплаты: срок продлён сразу (`applied`) или продлит фоновая задача (`pending`), план 3.2."""

    payment_id: str | None  # None только у понижения тарифа: платежа у него нет (spec 4.4)
    state: Literal["applied", "pending"]
    kind: QuoteKind | Literal["topup"]  # what was paid: the quote kind, or a balance topup
    subscription_id: str | None = None
    grant_end: datetime | None = None
    repeated: bool = False  # оплата уже была записана раньше, повтор обновления

    def __post_init__(self) -> None:
        super().__post_init__()
        if (self.payment_id is None) != (self.kind == "downgrade"):
            raise ValueError(
                "Settlement: без платежа бывает только понижение тарифа, и у него платежа нет"
            )
        if self.kind == "downgrade" and self.state != "applied":
            raise ValueError("Settlement: понижение применяется сразу")
        if self.kind == "topup" and (self.subscription_id or self.grant_end):
            raise ValueError("Settlement: a topup changes no subscription")


@dataclass(frozen=True)
class MerchantMethod(_Model):
    """Способ оплаты по ссылке мерчанта с минимальной суммой (план 5.2, spec 2.5)."""

    id: str
    title: str
    min_kop: int


@dataclass(frozen=True)
class InvoiceState(_Model):
    """Состояние ссылки на оплату: ready(url, expires_at), preparing или failed(reason), план 3.2."""

    status: Literal["ready", "preparing", "failed"]
    url: str | None = None
    expires_at: datetime | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if (self.status == "ready") != (self.url is not None):
            raise ValueError("InvoiceState: ссылка есть только у ready")


@dataclass(frozen=True)
class PaymentCheck(_Model):
    """Итог «Проверить оплату»: `settlement` есть только у paid (spec 4.5, план 3.3)."""

    status: CheckStatus
    settlement: Settlement | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if (self.status == "paid") != (self.settlement is not None):
            raise ValueError("PaymentCheck: итог оплаты есть только у paid")


# Основной баланс


@dataclass(frozen=True)
class BalanceAccount(_Model):
    """Остатки пользователя: основной баланс и бонусы (spec 4.13, 3.3 bot_users)."""

    balance_kop: int
    bonus_balance_kop: int = 0  # может уйти в минус после сторно

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.balance_kop < 0:
            raise ValueError("Основной баланс не бывает меньше нуля")


@dataclass(frozen=True)
class LedgerEntry(_Model):
    """Строка «Истории операций»: запись основного баланса или бонусов (spec 4.13)."""

    id: str
    account: LedgerAccount
    kind: str  # BalanceEntryKind у balance, BonusEntryKind у bonus
    amount_kop: int  # плюс начисление, минус списание
    created_at: datetime
    payment_id: str | None = None


@dataclass(frozen=True)
class LedgerPage(_Model):
    """Страница истории, новые сверху, по 10 (spec 4.13)."""

    entries: tuple[LedgerEntry, ...]
    next_cursor: str | None = None


@dataclass(frozen=True)
class TopupRequest(_Model):
    """Пополнение основного баланса; с `then_pay_quote_id` это «Пополнить и оплатить» (spec 4.13)."""

    request_key: str
    amount_kop: int
    method: Literal["merchant", "stars"]
    merchant_method: str | None = None
    then_pay_quote_id: str | None = None
    receipt_email: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.amount_kop <= 0:
            raise ValueError("Сумма пополнения должна быть больше нуля")


# Рефералка и вывод


@dataclass(frozen=True)
class ReferralLevel(_Model):
    """Уровень рефералки: процент и что он принёс пользователю (spec 4.14)."""

    level: int  # 1–3
    percent: Decimal
    invited: int = 0
    earned_kop: int = 0


@dataclass(frozen=True)
class ReferralInfo(_Model):
    """Экран рефералки: ссылка, уровни, куда идут начисления и остатки (spec 4.14)."""

    ref_code: str
    levels: tuple[ReferralLevel, ...]
    # bonus: начисления идут бонусами; withdrawal: на реферальный баланс с выводом.
    payout: Literal["bonus", "withdrawal"]
    bonus_balance_kop: int = 0
    referral_balance_kop: int = 0  # может уйти в минус после сторно, тогда вывод недоступен
    welcome_percent: Decimal = Decimal(0)


@dataclass(frozen=True)
class PayoutDetailsHint(_Model):
    """Привязанные реквизиты без расшифровки: способ и подсказка (spec 3.3 payout_details)."""

    method: PayoutMethod
    hint: str  # банк и последние 4 цифры, начало и конец адреса
    updated_at: datetime


@dataclass(frozen=True)
class WithdrawalRequest(_Model):
    """Заявка на вывод реферального вознаграждения (spec 3.3 withdrawal_requests, 4.14)."""

    id: str
    method: PayoutMethod
    amount_kop: int
    status: WithdrawalStatus
    details_hint: str
    created_at: datetime
    flags: tuple[WithdrawalFlag, ...] = ()  # только подсказка владельцу
    reason: str | None = None  # причина отказа, её видит пользователь
    decided_at: datetime | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.amount_kop <= 0:
            raise ValueError("Сумма вывода должна быть больше нуля")


# Поддержка

TICKET_BODY_LIMIT = 4000
"""Longest text or caption of one support message (spec 3.3 support_messages.body)."""


@dataclass(frozen=True)
class Ticket(_Model):
    """Обращение в поддержку через бота (spec 3.3 support_tickets, 8.7)."""

    id: str
    seq: int  # «Обращение #12»
    status: TicketStatus
    created_at: datetime
    last_message_at: datetime
    just_opened: bool = False  # этот вызов открыл обращение: бот отвечает «Обращение #N принято»
