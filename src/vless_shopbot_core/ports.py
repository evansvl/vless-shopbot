"""Порты ядра: атомарные операции магазина, а не таблицы (план 3.1, 3.2, spec 8.5).

Каждый вызов получает `ShopScope`; ядро передаёт его дальше и не разбирает. Каждая операция
атомарна и идемпотентна в БД своей реализации: hosted выполняет её в короткой транзакции
с блокировками spec 4.4 и 4.5, standalone оборачивает движок `vless_shopbot_infrastructure`. Во время
вызовов Bot API транзакция не открыта. Отказы это `errors.DomainError` и её подклассы, временные
ошибки `errors.TemporaryFailure`: ядро её не гасит (spec 8.5).

Повтор обновления. После ответа 500 Telegram присылает то же обновление снова (spec 8.5). Поэтому
каждый метод, который создаёт или тратит что-то (подписку, платёж, заявку, сообщение, попытку),
принимает `request_key` вида `tg:<bot_id>:<update_id>` (у событий платформы id события): повтор
с тем же ключом ничего не меняет и возвращает прежний результат. Ключ уникален в паре
(метод, ключ): `to_customer` и `to_owner` из одного обновления могут нести один ключ. Если одно
обновление вызывает один и тот же метод несколько раз, ядро добавляет к ключу суффикс шага:
`tg:<bot_id>:<update_id>:ready`, `...:owner`; реализация суффикс не разбирает. Остальные изменяющие
методы идемпотентны по значению: `Customers.*`, `Promos.activate`, `Referrals.save_payout_details`,
`SettingsEditor.save` записывают одно и то же; `Payments.settle` и `mark_refunded` идемпотентны
по id платежа и `tg_charge_id`; `MerchantGateway.request_invoice` и `request_check` по id платежа
(повторная проверка ставит ту же задачу или снова спрашивает провайдера, а оплату записывает
`settle`); `request_sync` и `Jobs.schedule` по своей записи.

Имена методов не повторяются между портами `Backends`: один объект может реализовать все порты.

Все порты асинхронные, кроме `Clock` и `OperationsQueue`: очередь операций зовёт синхронная
веб-админка, и в 1.1 она переезжает без изменений (план 3.5).

Состояния диалогов не порт: это aiogram `BaseStorage`, ключ `StorageKey` уже содержит bot_id,
chat_id и user_id (план 3.2, 3.3).
"""

from __future__ import annotations

import inspect
import types
import typing
from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import datetime
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from .models import (
    BalanceAccount,
    BotHandle,
    ClaimResult,
    ConnectionInfo,
    Customer,
    Device,
    DeviceRemoval,
    InvoiceState,
    JobRequest,
    LedgerPage,
    LegalSet,
    LoadedSettings,
    MerchantMethod,
    MessageRef,
    Outgoing,
    OwnerEvent,
    Payment,
    PaymentCheck,
    PaymentFact,
    PaymentRequest,
    PayoutDetailsHint,
    PayoutMethod,
    ProfileStats,
    Promo,
    Purpose,
    Quote,
    QuoteRequest,
    ReferralInfo,
    SalesStatus,
    Settlement,
    ShopScope,
    Subscription,
    SubscriptionExtras,
    TariffGroup,
    TgUser,
    Ticket,
    TopupRequest,
    TrialOffer,
    WithdrawalRequest,
)
from .operations import OperationsQueue

if TYPE_CHECKING:
    # Схема настроек и описание формы появляются в строке 1.2 (план 5.2).
    from .settings import SettingsForm, ShopSettings

S = ShopScope

__all__ = [
    "Backends",
    "Balance",
    "BotDirectory",
    "Catalog",
    "Clock",
    "Customers",
    "Jobs",
    "Legal",
    "MerchantGateway",
    "OperationsQueue",
    "Outbox",
    "PanelBackend",
    "Payments",
    "Promos",
    "Referrals",
    "SettingsEditor",
    "SettingsSource",
    "Storefront",
    "SubscriptionExtrasSource",
    "Subscriptions",
    "SupportDesk",
]


@runtime_checkable
class BotDirectory(Protocol):
    """Боты hosted-процесса; standalone он не нужен (план 3.3, 3.4)."""

    async def resolve(self, bot_id: str) -> BotHandle | None:
        """Токен, `ShopScope` и рабочий ли бот; None, если бота нет (план 3.2, spec 8.5)."""


@runtime_checkable
class SettingsSource(Protocol):
    async def load(self, s: S) -> LoadedSettings:
        """Valid settings, with a default and a warning for each stored value the schema rejects; read per update in hosted (план 7.2, spec 8.2)."""

    async def revision(self, s: S) -> str:
        """Метка версии настроек для кэша на время одного обновления (план 3.2)."""


@runtime_checkable
class SettingsEditor(Protocol):
    """Только у standalone: в hosted форму сохраняет код кабинета (план 3.2, 5.4)."""

    async def form(self) -> SettingsForm:
        """Группы, поля, значения и блокировки env для экрана настроек (план 5.2, 5.4)."""

    async def save(self, patch: Mapping[str, object], actor: str) -> ShopSettings:
        """Сохраняет правку или бросает `SettingsInvalid` с ошибками по полям (план 5.2, 5.6)."""


@runtime_checkable
class Legal(Protocol):
    async def current(self, s: S) -> LegalSet | None:
        """Текущие редакции соглашения и политики; None, пока документы не опубликованы (spec 8.6)."""


@runtime_checkable
class Storefront(Protocol):
    async def status(self, s: S) -> SalesStatus:
        """Можно ли продавать и продлевать сейчас; правила 4.4 считает реализация (план 3.2, spec 8.5)."""


@runtime_checkable
class Customers(Protocol):
    async def touch(self, s: S, user: TgUser, start: str | None) -> Customer:
        """Создаёт или обновляет пользователя по обновлению, `ref_<код>` из /start (план 3.3, spec 8.3)."""

    async def accept_terms(self, s: S, customer_id: str, docs: LegalSet) -> Customer:
        """Записывает согласие с этими редакциями соглашения и политики (spec 8.6, «Согласие»)."""

    async def set_receipt_email(self, s: S, customer_id: str, email: str | None) -> None:
        """Почта для чека; None стирает её (spec 3.3 bot_users.email, 8.3)."""


@runtime_checkable
class Catalog(Protocol):
    async def capabilities(self, s: S) -> frozenset[str]:
        """Возможности реализации из `models.CAPABILITIES`: экран без возможности скрыт (план 3.2)."""

    async def tariffs(
        self, s: S, customer_id: str, purpose: Purpose, subscription_id: str | None
    ) -> list[TariffGroup]:
        """Тарифы, которые сейчас можно оплатить для этой цели, в порядке кнопок (план 3.3, spec 3.3)."""

    async def trial(self, s: S, customer_id: str) -> TrialOffer | None:
        """Пробный период, если он доступен пользователю (план 3.3, spec 4.4)."""

    async def quote(self, s: S, customer_id: str, request: QuoteRequest) -> Quote:
        """Расчёт `shop_core.pricing.quote` со снимком для счёта (план 3.2, spec 8.5)."""


@runtime_checkable
class Subscriptions(Protocol):
    async def list(self, s: S, customer_id: str) -> list[Subscription]:
        """Подписки пользователя в этом боте (план 3.2, spec 8.3)."""

    async def get(self, s: S, customer_id: str, subscription_id: str) -> Subscription | None:
        """Подписка пользователя; чужая или несуществующая даёт None (план 3.2, spec 8.2)."""

    async def connection(self, s: S, customer_id: str, subscription_id: str) -> ConnectionInfo:
        """Ссылка на подписку на домене бота или из настроек (план 3.3, spec 4.12)."""

    async def start_trial(self, s: S, customer_id: str, request_key: str) -> Subscription:
        """Grants the trial once per customer of the bot; used or not allowed: `Conflict` (code trial_used or trial_disabled), no consent: `TermsRequired`, sales closed: `SalesClosed` (spec 4.4)."""

    async def request_new_link(
        self, s: S, customer_id: str, subscription_id: str, request_key: str
    ) -> None:
        """Отзывает ссылку и ставит синхронизацию с панелью (план 3.3, spec 4.4)."""

    async def claim(self, s: S, customer_id: str, old_link: str, request_key: str) -> ClaimResult:
        """Привязка старой подписки из импорта, не больше 5 попыток в сутки; возможность `claim` (spec 4.10)."""

    async def profile(self, s: S, customer_id: str) -> ProfileStats:
        """Цифры профиля пользователя (план 3.2)."""


@runtime_checkable
class Promos(Protocol):
    """Только с возможностью `promos` (план 3.2)."""

    async def active(self, s: S, customer_id: str) -> Promo | None:
        """Введённый промокод, который применится к следующей оплате (spec 3.3 bot_users.pending_promo_code_id)."""

    async def activate(self, s: S, customer_id: str, code: str) -> Promo:
        """Проверяет и запоминает промокод или бросает `InvalidInput` (план 3.2, spec 4.5)."""

    async def apply_days(
        self, s: S, customer_id: str, code: str, subscription_id: str | None, request_key: str
    ) -> Subscription:
        """Applies a free_days code: extends the subscription, or without one creates it on the code's `tariff_id` (план 3.2, spec 3.3 promo_codes, 4.4)."""


@runtime_checkable
class Referrals(Protocol):
    """Рефералка и вывод вознаграждения; только с возможностью `referrals` (план 10.10, spec 4.14)."""

    async def info(self, s: S, customer_id: str) -> ReferralInfo:
        """Экран рефералки: уровни, начисления, остатки (план 3.2, spec 4.14)."""

    async def payout_details(self, s: S, customer_id: str) -> list[PayoutDetailsHint]:
        """Привязанные реквизиты, только подсказки без расшифровки (spec 4.14, «Реквизиты»)."""

    async def save_payout_details(
        self, s: S, customer_id: str, method: PayoutMethod, details: str
    ) -> PayoutDetailsHint:
        """Проверяет формат, шифрует и сохраняет реквизиты способа или бросает `InvalidInput` (spec 4.14)."""

    async def withdrawal(self, s: S, customer_id: str) -> WithdrawalRequest | None:
        """Заявка в работе или последняя решённая, для экрана рефералки (spec 4.14)."""

    async def request_withdrawal(
        self,
        s: S,
        customer_id: str,
        method: PayoutMethod,
        amount_kop: int,
        details_seen: datetime,
        request_key: str,
    ) -> WithdrawalRequest:
        """Holds the amount and creates a pending request; one already in work: `Conflict`, no saved details of the method or below its minimum: `InvalidInput`, short of funds: `InsufficientFunds`; details saved since `details_seen` (their `PayoutDetailsHint.updated_at` on the confirm screen): `Conflict` code payout_details_changed; a repeat by key gives the first result before any check; tells the owner once with `OwnerEvent` withdrawal_requested, in the same transaction (spec 4.14)."""

    async def cancel_withdrawal(
        self, s: S, customer_id: str, withdrawal_id: str, request_key: str
    ) -> WithdrawalRequest:
        """pending → cancelled with the hold released and `OwnerEvent` withdrawal_cancelled to the owner; a closed request: `Stale` with code withdrawal_cancelled (already cancelled) or withdrawal_decided (already paid or rejected), read after the update moved no row (spec 4.14). The owner's paid or reject of a cancelled request is `Stale` withdrawal_cancelled too."""


@runtime_checkable
class Balance(Protocol):
    """Основной баланс пользователя бота, без вывода (план 10.10, spec 4.13)."""

    async def account(self, s: S, customer_id: str) -> BalanceAccount:
        """Основной и бонусный балансы пользователя (spec 4.13, 3.3 bot_users)."""

    async def history(
        self, s: S, customer_id: str, cursor: str | None = None, limit: int = 10
    ) -> LedgerPage:
        """«История операций»: записи баланса и бонусов, новые сверху (spec 4.13)."""

    async def topup(self, s: S, customer_id: str, request: TopupRequest) -> Payment:
        """Opens a topup payment; a new «top up and pay» cancels the previous pending one; balance off: `Conflict` code balance_disabled (spec 4.13)."""

    async def pay(self, s: S, customer_id: str, quote_id: str, request_key: str) -> Settlement:
        """Оплата заказа с баланса одной операцией; не хватает: `InsufficientFunds` (spec 4.13)."""

    async def then_paid(self, s: S, customer_id: str, topup_id: str) -> Payment | None:
        """The order a «top up and pay» topup paid (`then_pay:<id>`), None until then or if kept; not the customer's topup: `NotFound` (spec 4.13)."""


@runtime_checkable
class Payments(Protocol):
    async def open(self, s: S, customer_id: str, request: PaymentRequest) -> Payment:
        """Invoice for the customer's quote; a pending one younger than 15 minutes with the same method and order is given again; foreign quote: `NotFound`, expired: `Stale`, no consent: `TermsRequired`; with the main balance on, an order is paid only from it: `Conflict` code balance_only (spec 4.5, 4.13, 8.2, 8.6)."""

    async def redeem(self, s: S, customer_id: str, quote_id: str, request_key: str) -> Settlement:
        """Order without an external invoice: total 0 or bonuses (method bonus), a downgrade without a payment; an order that needs payment: `Conflict` (spec 4.4, 4.5)."""

    async def for_payer(self, s: S, payment_id: str, payer_tg_id: int) -> Payment | None:
        """Платёж этого плательщика без сетевых вызовов, для `pre_checkout_query` (план 3.2, spec 4.5)."""

    async def settle(self, s: S, payment_id: str, fact: PaymentFact) -> Settlement:
        """Записывает подтверждённую оплату, срок продлевается ровно один раз (план 3.2, spec 4.5)."""

    async def mark_refunded(self, s: S, payment_id: str, tg_charge_id: str) -> Payment:
        """Records `refunded_payment` of stars and the reversals; a repeat changes nothing; a charge id of another payment: `NotFound` (spec 4.5, 4.14)."""

    async def claim_stars_invoice(self, s: S, payment_id: str) -> bool:
        """Marks the stars invoice of the payment as being sent: True for the first call, and again only for a claim older than `INVOICE_CLAIM_TTL` (a crash before `sendInvoice`) that `stars_invoice_sent` did not make final, so a repeat or a double tap sends no second invoice; unknown payment: `NotFound` (spec 4.5)."""

    async def release_stars_invoice(self, s: S, payment_id: str) -> None:
        """Takes the mark of `claim_stars_invoice` back when Telegram did not take the invoice, so a repeat sends it (spec 4.5)."""

    async def stars_invoice_sent(self, s: S, payment_id: str) -> None:
        """Makes the claim final once Telegram took the invoice: it is never claimed again (spec 4.5)."""


@runtime_checkable
class MerchantGateway(Protocol):
    async def methods(self, s: S) -> list[MerchantMethod]:
        """Включённые способы оплаты по ссылке мерчанта (план 3.2, 5.2)."""

    async def request_invoice(self, s: S, payment_id: str, notice: MessageRef) -> InvoiceState:
        """Создаёт ссылку сразу или ставит `payment.create` и отвечает preparing (план 3.3, spec 4.5)."""

    async def request_check(self, s: S, payment_id: str) -> PaymentCheck:
        """«Проверить оплату»: итог сразу или checking с итогом через Outbox (план 3.3, spec 4.5)."""


@runtime_checkable
class PanelBackend(Protocol):
    async def request_sync(self, s: S, subscription_id: str) -> None:
        """Ставит синхронизацию подписки с панелью Remnawave (план 3.3, spec 5.6)."""

    async def devices(self, s: S, subscription: Subscription) -> list[Device]:
        """Устройства подписки с лимитом, прямым вызовом панели (план 3.3, spec 5.6)."""

    async def remove_devices(
        self, s: S, subscription: Subscription, hwids: list[str], bulk: bool, request_key: str
    ) -> DeviceRemoval:
        """Removes the devices («Отключить все»: `bulk`), done or queued; the owner's ban: `Forbidden` code device_unlink_blocked; the panel down, nothing sent: `TemporaryFailure`; its data unverified: `Conflict` code panel_review_required if nothing was sent, else "review" (план 3.3, spec 5.6, row 3.8)."""


@runtime_checkable
class SubscriptionExtrasSource(Protocol):
    """Only where the backend keeps it (row 3.3): standalone; hosted leaves the port out."""

    async def subscription_extras(
        self, s: S, customer_id: str, subscription_id: str
    ) -> SubscriptionExtras:
        """The panel's last report of the subscription; foreign: `NotFound` (план 3.3)."""


@runtime_checkable
class Outbox(Protocol):
    async def to_customer(
        self, s: S, customer_id: str, message: Outgoing, request_key: str
    ) -> None:
        """Сообщение не в ответ на действие через бот пользователя; hosted через `tg.send` (план 3.3, spec 8.2)."""

    async def to_owner(self, s: S, event: OwnerEvent, request_key: str) -> None:
        """Событие владельцу: hosted через бот-менеджер, standalone в чат владельца, пока он в `admin_ids`, иначе первого из них (план 3.3, spec 2.6)."""


@runtime_checkable
class Jobs(Protocol):
    async def schedule(self, s: S, job: JobRequest) -> None:
        # A job with `fact` keeps it and `payer` until it runs: the only record of a charge or
        # refund the port refused, one job per `fact.tg_charge_id`. `jobs.run_job` runs them.
        """Ставит `payment_check`, `stars_scan` или `stars_refund` на `run_at` (план 3.2, spec 4.5)."""


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime:
        """Текущее время в UTC с часовым поясом (план 3.2)."""


@runtime_checkable
class SupportDesk(Protocol):
    """Обращения через бота; имя `Support` занято моделью настроек (план 3.6a, spec 8.7)."""

    async def open_or_append(
        self, s: S, customer_id: str, text: str | None, file_id: str | None, request_key: str
    ) -> Ticket:
        """Добавляет сообщение в открытое обращение или открывает новое; лимиты дают `LimitReached` (spec 8.7)."""

    async def tickets(self, s: S, customer_id: str) -> list[Ticket]:
        """Обращения пользователя для экрана «Поддержка», новые сверху (план 3.2, spec 8.7)."""


@dataclass(frozen=True)
class Backends:
    """Набор портов одного магазина; hosted собирает его на бот (план 3.2, spec 8.5)."""

    settings: SettingsSource
    legal: Legal
    storefront: Storefront
    customers: Customers
    catalog: Catalog
    subscriptions: Subscriptions
    payments: Payments
    merchant: MerchantGateway
    panel: PanelBackend
    outbox: Outbox
    jobs: Jobs
    clock: Clock
    support_desk: SupportDesk
    balance: Balance
    promos: Promos | None = None
    referrals: Referrals | None = None
    extras: SubscriptionExtrasSource | None = None

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            port = _PORT_TYPES[item.name]
            if value is None and _OPTIONAL[item.name]:
                continue
            problems = [
                problem
                for name in _methods(port)
                if (problem := _mismatch(port, name, value)) is not None
            ]
            if problems:
                raise TypeError(
                    f"Backends.{item.name} не подходит к {port.__name__}: {'; '.join(problems)}"
                )


def _methods(port: type) -> list[str]:
    return sorted(
        name for name in vars(port) if not name.startswith("_") and callable(vars(port)[name])
    )


def _mismatch(port: type, name: str, value: object) -> str | None:
    """Чем метод реализации расходится с портом: нет метода или другие имена параметров."""
    method = getattr(value, name, None)
    if not callable(method):
        return f"нет метода {name}"
    expected = list(inspect.signature(vars(port)[name]).parameters)[1:]
    try:
        actual = list(inspect.signature(method).parameters.values())
    except (TypeError, ValueError):
        return f"{name}: не удалось прочитать параметры"
    names = [p.name for p in actual[: len(expected)]]
    extra = actual[len(expected) :]
    plain = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    variadic = (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
    if (
        names != expected
        or any(p.kind not in plain for p in actual[: len(expected)])
        or any(p.default is inspect.Parameter.empty and p.kind not in variadic for p in extra)
    ):
        return f"{name}({', '.join(p.name for p in actual)}) вместо {name}({', '.join(expected)})"
    return None


def _port_types() -> tuple[dict[str, type], dict[str, bool]]:
    hints = typing.get_type_hints(Backends)
    ports, optional = {}, {}
    for name, hint in hints.items():
        args = typing.get_args(hint) if isinstance(hint, types.UnionType) else ()
        ports[name] = next((arg for arg in args if arg is not type(None)), hint)
        optional[name] = type(None) in args
    return ports, optional


_PORT_TYPES, _OPTIONAL = _port_types()
