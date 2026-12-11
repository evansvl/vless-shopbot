"""Settings schema of the shop (plan 5.2, spec 8.4).

`ShopSettings` is shared: the standalone settings screen and the vpn.supply cabinet form are both
built from it. `InstallSettings` exists only in standalone: in hosted the platform supplies the
bot token, panel and merchant keys from its own tables. `StandaloneSettings` puts both under
`shop.*` and `install.*`, the names used in plan 5.1.

Group classes end with `Settings` (`BalanceSettings`), because `Balance` and `Referrals` are ports.
All models are frozen and reject unknown keys. Money is in kopecks (`*_kop`), percents are `Decimal`.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Literal, get_args
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)
from pydantic_core import InitErrorDetails

from ..models import PayoutMethod
from ..texts import MESSAGE_LIMIT, override_errors
from .meta import ui
from .validators import (
    BotCode,
    BotToken,
    Hostname,
    MethodId,
    Password,
    PlainSecret,
    TelegramId,
    TextKey,
    Timezone,
    WebhookSecret,
    admin_ids_list,
    blank_to_none,
    decimal_input,
    decimal_range,
    fail,
    http_url,
    int_range,
    optional,
    percent,
    split_lines,
    split_numbers,
    split_words,
    text,
    tme_channel,
    unique,
)

SCHEMA_VERSION = 1
PAYOUT_METHODS: tuple[str, ...] = get_args(PayoutMethod)
DEFAULT_WITHDRAWAL_MIN_KOP = 10_000  # 100 ₽, the old `minimum_withdrawal` default
MAX_WITHDRAWAL_MIN_KOP = 3_650_000  # 36 500 ₽, the old upper limit
DEFAULT_MIN_PAYMENT_KOP = 100  # spec 3.7 `min_payment_kop`: 1 ₽
MAX_MIN_PAYMENT_KOP = 1_000_000  # 10 000 ₽


class _Group(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


def _missing(field: str, message: str, reset: str) -> Exception:
    """Cross-field error at `field`; `reset` is the flag `load_stored` turns off to fix it."""
    return fail("required", message, field=field, reset=reset)


# Shop: shared by standalone and hosted


class BrandSettings(_Group):
    name: Annotated[str, AfterValidator(text(100))] = Field(
        "",
        json_schema_extra=ui(
            "Название сервиса",
            "brand_support",
            10,
            "Как бот и документы называют сервис, например «Example VPN». "
            "Без названия документы не публикуются и бот не продаёт.",
            step="shop",
            required=True,
        ),
    )


class SupportSettings(_Group):
    """Support goes through the bot as tickets (spec 8.7); a link is only an extra contact.

    Mapping of old settings: `support_user` (the support link, `site:support_user`) moves to
    `extra_contact`; `support_text` moves to `texts.overrides["support_text"]`. The migration itself
    is done by the standalone settings source (plan row 2.x, rule 6.2).
    """

    extra_contact: http_url("https://t.me/example_vpn_help") = Field(
        None,
        json_schema_extra=ui(
            "Дополнительный контакт",
            "brand_support",
            20,
            "Показывается в разделе «Поддержка» под кнопкой обращения, например "
            "https://t.me/example_vpn_help. Сюда переносится прежняя ссылка поддержки. "
            "Необязательно.",
            widget="url",
            step="shop",
        ),
    )


class ChannelSettings(_Group):
    url: http_url("https://t.me/example_vpn") = Field(
        None,
        json_schema_extra=ui(
            "Канал",
            "channel",
            10,
            "Ссылка на канал проекта, например https://t.me/example_vpn.",
            widget="url",
            step="shop",
        ),
    )
    required: bool = Field(
        False,
        json_schema_extra=ui(
            "Обязательная подписка",
            "channel",
            20,
            "Бот попросит подписаться на канал перед покупкой. Нужен публичный канал.",
            step="shop",
        ),
    )

    @model_validator(mode="after")
    def _coherent(self) -> ChannelSettings:
        if self.required and not self.url:
            raise _missing(
                "required",
                "Включена обязательная подписка, но канал не указан. "
                "Укажите ссылку на публичный канал вида https://t.me/example_vpn.",
                "required",
            )
        if self.required and self.url and tme_channel(self.url) is None:
            raise fail(
                "channel_not_public",
                "Для обязательной подписки нужен публичный канал вида https://t.me/example_vpn.",
                field="url",
                reset="required",
            )
        return self


def _instruction(label: str, order: int) -> object:
    return Field(
        None,
        json_schema_extra=ui(
            label, "instructions", order, "Ссылка на инструкцию по подключению.", widget="url"
        ),
    )


_InstructionUrl = http_url("https://example.com/android")


class InstructionsSettings(_Group):
    android: _InstructionUrl = _instruction("Android", 10)
    ios: _InstructionUrl = _instruction("iOS", 20)
    windows: _InstructionUrl = _instruction("Windows", 30)
    macos: _InstructionUrl = _instruction("macOS", 40)
    linux: _InstructionUrl = _instruction("Linux", 50)


class TrialSettings(_Group):
    days: Annotated[
        int, AfterValidator(int_range(0, 365, "Пробный период: от 0 до 365 дней. 0 выключает."))
    ] = Field(
        3,
        json_schema_extra=ui(
            "Длительность, дней", "trial", 10, "0 выключает пробный период. Не больше 365 дней."
        ),
    )


_stars_rate = decimal_range(
    Decimal("0.01"), Decimal(10_000), "Курс звёзд: от 0,01 до 10 000 ₽ за звезду.", places=6
)


class PaymentSettings(_Group):
    methods: dict[MethodId, bool] = Field(
        default_factory=dict,
        json_schema_extra=ui(
            "Способы оплаты по ссылке",
            "payments",
            10,
            "Какие способы мерчанта показывать в боте. Список отдаёт платёжный провайдер.",
        ),
    )
    stars_enabled: bool = Field(
        False,
        json_schema_extra=ui(
            "Звёзды Telegram",
            "payments",
            20,
            "Оплата звёздами прямо в Telegram. В vpn.supply это настройка команды.",
            step="payments",
            scope="team",
        ),
    )
    stars_rate: Annotated[
        Decimal | None,
        BeforeValidator(lambda value: blank_to_none(decimal_input(value))),
        AfterValidator(optional(_stars_rate)),
    ] = Field(
        None,
        json_schema_extra=ui(
            "Курс звёзд, ₽ за звезду",
            "payments",
            30,
            "Подставляет цену тарифа в звёздах и пересчитывает сумму при оплате звёздами.",
            step="payments",
            scope="team",
        ),
    )
    ask_receipt_email: bool = Field(
        True,
        json_schema_extra=ui(
            "Почта для чека",
            "payments",
            40,
            "Перед оплатой по ссылке бот спросит почту для чека. Шаг можно пропустить.",
        ),
    )
    # A platform constant in hosted (spec 3.7), so only the standalone screen shows it.
    min_payment_kop: Annotated[
        int,
        AfterValidator(
            int_range(1, MAX_MIN_PAYMENT_KOP, "Минимальный платёж: от 0,01 до 10 000 ₽.")
        ),
    ] = Field(
        DEFAULT_MIN_PAYMENT_KOP,
        json_schema_extra=ui(
            "Минимальный платёж по ссылке",
            "payments",
            50,
            "Меньше этой суммы по ссылке не платят: бонусов берётся меньше, а заказ дешевле "
            "минимума и без бонусов проводится без счёта. Пополнение начинается с этой суммы.",
            widget="money",
            modes="standalone",
        ),
    )

    @model_validator(mode="after")
    def _coherent(self) -> PaymentSettings:
        if self.stars_enabled and self.stars_rate is None:
            raise _missing(
                "stars_rate",
                "Укажите курс звёзд: без него оплату звёздами не включить.",
                "stars_enabled",
            )
        return self


def _reminders(value: list[int]) -> list[int]:
    if len(value) > 5:
        raise fail("too_many_items", "Не больше 5 напоминаний.")
    return sorted(set(value), reverse=True)


class ReminderSettings(_Group):
    hours_before: Annotated[
        list[
            Annotated[
                int,
                AfterValidator(
                    int_range(1, 720, "Напоминание: от 1 до 720 часов до окончания подписки.")
                ),
            ]
        ],
        BeforeValidator(split_words),
        AfterValidator(_reminders),
    ] = Field(
        default_factory=lambda: [72, 24],
        json_schema_extra=ui(
            "За сколько часов напомнить",
            "reminders",
            10,
            "Через запятую, например 72, 24. После окончания бот пишет ещё раз сам.",
        ),
    )


_LevelPercent = percent("Процент уровня: от 0 до 100.")


def _levels(value: list[Decimal]) -> list[Decimal]:
    if not 1 <= len(value) <= 3:
        raise fail("levels_count", "Уровней рефералки: от 1 до 3.")
    if sum(value) > 100:
        raise fail("levels_sum", "Сумма процентов по уровням не может быть больше 100.")
    if value[0] == 0 and any(level != 0 for level in value[1:]):
        # The document renderer rejects this shape too: no reward on level 1 but on level 2.
        raise fail(
            "levels_first_zero",
            "У первого уровня 0%, а у следующих нет. "
            "Задайте процент первого уровня или обнулите остальные.",
        )
    # Trailing zero levels pay nothing: drop them, keeping at least one level.
    while len(value) > 1 and value[-1] == 0:
        value = value[:-1]
    return value


_MinKop = Annotated[
    int,
    AfterValidator(int_range(1, MAX_WITHDRAWAL_MIN_KOP, "Минимум вывода: от 0,01 до 36 500 ₽.")),
]


def _minimum(label: str, order: int) -> object:
    return Field(
        DEFAULT_WITHDRAWAL_MIN_KOP,
        json_schema_extra=ui(
            label,
            "withdrawal",
            order,
            "С этой суммы на реферальном балансе можно подать заявку.",
            capability="referrals",
            widget="money",
        ),
    )


class WithdrawalMinimums(_Group):
    """Minimum withdrawal per payout method, in kopecks (spec 4.14 `withdrawal.min_kop`)."""

    sbp: _MinKop = _minimum("Минимум для СБП", 30)
    card: _MinKop = _minimum("Минимум для карты", 31)
    usdt_trc20: _MinKop = _minimum("Минимум для USDT TRC20", 32)
    ton: _MinKop = _minimum("Минимум для TON", 33)

    def for_method(self, method: PayoutMethod) -> int:
        return getattr(self, method)


class WithdrawalSettings(_Group):
    enabled: bool = Field(
        False,
        json_schema_extra=ui(
            "Вывод вознаграждения",
            "withdrawal",
            10,
            "Выключен: вознаграждение идёт бонусами. Включён: на реферальный баланс с выводом. "
            "Выплаты по заявкам вы делаете сами.",
            capability="referrals",
        ),
    )
    methods: Annotated[list[PayoutMethod], BeforeValidator(split_words), AfterValidator(unique)] = (
        Field(
            default_factory=list,
            json_schema_extra=ui(
                "Способы вывода",
                "withdrawal",
                20,
                "Какие реквизиты можно привязать для вывода.",
                capability="referrals",
            ),
        )
    )
    min_kop: WithdrawalMinimums = WithdrawalMinimums()

    @model_validator(mode="after")
    def _coherent(self) -> WithdrawalSettings:
        if self.enabled and not self.methods:
            raise _missing("methods", "Выберите хотя бы один способ вывода.", "enabled")
        return self


class ReferralSettings(_Group):
    enabled: bool = Field(
        True,
        json_schema_extra=ui("Реферальная программа", "referrals", 10, capability="referrals"),
    )
    levels: Annotated[
        list[_LevelPercent],
        BeforeValidator(split_numbers),
        AfterValidator(_levels),
    ] = Field(
        default_factory=lambda: [Decimal(10)],
        json_schema_extra=ui(
            "Вознаграждение по уровням, %",
            "referrals",
            20,
            "От 1 до 3 чисел через запятую с пробелом: первый уровень, второй, третий. Например 10, 3, 1.",
            capability="referrals",
        ),
    )
    welcome_percent: percent("Скидка приглашённому: от 0 %, меньше 100 %.", below_high=True) = (
        Field(
            Decimal(5),
            json_schema_extra=ui(
                "Скидка приглашённому, %",
                "referrals",
                30,
                "Скидка на первую оплату по реферальной ссылке. 0 выключает.",
                capability="referrals",
            ),
        )
    )
    cap: percent("Предел скидки: от 0 до 100 %.") = Field(
        Decimal(100),
        json_schema_extra=ui(
            "Предел общей скидки, %",
            "referrals",
            40,
            "Больше этой доли цены скидки вместе не дают.",
            capability="referrals",
        ),
    )
    bonus_cap: percent("Доля оплаты бонусами: от 0 до 100 %.") = Field(
        Decimal(100),
        json_schema_extra=ui(
            "Доля заказа бонусами, %",
            "referrals",
            50,
            "Какую часть цены можно оплатить бонусами.",
            capability="bonuses",
        ),
    )
    withdrawal: WithdrawalSettings = WithdrawalSettings()


class BalanceSettings(_Group):
    enabled: bool = Field(
        False,
        json_schema_extra=ui(
            "Основной баланс",
            "balance",
            10,
            "Включён: пользователь пополняет баланс, а заказы оплачиваются только с баланса. "
            "Вывода с основного баланса нет.",
        ),
    )


class MenuSettings(_Group):
    show_expiry: bool = Field(
        True,
        json_schema_extra=ui(
            "Дата окончания подписки в меню",
            "menu",
            10,
            "Главное меню показывает, до какого числа действует подписка.",
        ),
    )


def _clients(value: list[str]) -> list[str]:
    if len(value) > 5:
        raise fail("too_many_items", "Не больше 5 приложений.")
    return unique(value)


class DocumentsSettings(_Group):
    refund_hours: Annotated[
        int,
        AfterValidator(int_range(1, 720, "Срок обращения за возвратом: от 1 до 720 часов.")),
    ] = Field(
        24,
        json_schema_extra=ui(
            "Срок обращения за возвратом, часов",
            "documents",
            10,
            "Этот срок называет пользовательское соглашение в разделе «Возвраты».",
        ),
    )
    clients: Annotated[
        list[Annotated[str, AfterValidator(text(40))]],
        BeforeValidator(split_lines),
        AfterValidator(_clients),
    ] = Field(
        default_factory=list,
        json_schema_extra=ui(
            "Приложения для подключения",
            "documents",
            20,
            "Их называет соглашение, например Happ, v2RayTun. "
            "Пусто: первые приложения из конфига страницы подписки Remnawave.",
        ),
    )


def _catalog_overrides(value: dict[str, str]) -> dict[str, str]:
    """Keys, length, placeholders and Telegram HTML are checked by the text catalog (spec 8.4)."""
    problems = override_errors(value)
    if problems:
        raise ValidationError.from_exception_data(
            "TextsSettings",
            [
                InitErrorDetails(
                    type=fail("text_override", message[:1].upper() + message[1:]),
                    loc=(key,),
                    input=None,
                )
                for key, message in problems.items()
            ],
        )
    return value


class TextsSettings(_Group):
    overrides: Annotated[
        dict[TextKey, Annotated[str, AfterValidator(text(MESSAGE_LIMIT, multiline=True))]],
        AfterValidator(_catalog_overrides),
    ] = Field(
        default_factory=dict,
        json_schema_extra=ui(
            "Тексты бота",
            "texts",
            10,
            "Свои тексты вместо стандартных, HTML Telegram. Предел длины у каждого текста свой.",
        ),
    )


class AppearanceSettings(_Group):
    custom_emoji: bool = Field(
        True,
        json_schema_extra=ui(
            "Свои эмодзи на кнопках",
            "appearance",
            10,
            "Custom emoji Telegram на кнопках бота. Выключите, если они не показываются.",
        ),
    )
    timezone: Timezone = Field(
        "Europe/Moscow",
        json_schema_extra=ui(
            "Часовой пояс", "appearance", 20, "Для дат в сообщениях бота, например Europe/Moscow."
        ),
    )


class ShopSettings(_Group):
    """Settings of one shop, the same in standalone and hosted (plan 5.2, spec 8.4)."""

    version: Literal[1] = SCHEMA_VERSION
    brand: BrandSettings = BrandSettings()
    support: SupportSettings = SupportSettings()
    channel: ChannelSettings = ChannelSettings()
    instructions: InstructionsSettings = InstructionsSettings()
    trial: TrialSettings = TrialSettings()
    payments: PaymentSettings = PaymentSettings()
    reminders: ReminderSettings = ReminderSettings()
    referrals: ReferralSettings = ReferralSettings()
    balance: BalanceSettings = BalanceSettings()
    menu: MenuSettings = MenuSettings()
    documents: DocumentsSettings = DocumentsSettings()
    texts: TextsSettings = TextsSettings()
    appearance: AppearanceSettings = AppearanceSettings()


# Install: standalone only


def _install(label: str, group: str, order: int, help: str = "", **hints: object) -> object:
    return ui(label, group, order, help, modes="standalone", **hints)


def _admin_ids(value: list[int]) -> list[int]:
    return unique(value)


class TelegramInstall(_Group):
    bot_code: BotCode = Field(
        None,
        json_schema_extra=_install(
            "ID бота",
            "telegram",
            5,
            "Создаётся при установке и не меняется: на нём держатся имена пользователей в панели.",
            readonly=True,
        ),
    )
    token: BotToken = Field(
        None,
        json_schema_extra=_install(
            "Токен бота",
            "telegram",
            10,
            "Возьмите в @BotFather командой /newbot.",
            step="telegram",
            env="TELEGRAM_BOT_TOKEN",
            required=True,
        ),
    )
    admin_ids: Annotated[
        list[TelegramId], BeforeValidator(admin_ids_list), AfterValidator(_admin_ids)
    ] = Field(
        default_factory=list,
        json_schema_extra=_install(
            "Telegram ID администраторов",
            "telegram",
            20,
            "Через запятую. Первый получает уведомления о покупках.",
            step="telegram",
            env="ADMIN_TELEGRAM_ID",
            required=True,
        ),
    )
    updates: Literal["webhook", "polling"] = Field(
        "webhook",
        json_schema_extra=_install(
            "Как бот получает обновления",
            "telegram",
            30,
            "Вебхуку нужен публичный адрес с https. Опросу публичный адрес не нужен.",
            step="telegram",
        ),
    )


class PanelInstall(_Group):
    url: http_url("https://panel.example.com") = Field(
        None,
        json_schema_extra=_install(
            "Адрес панели",
            "panel",
            10,
            "Адрес панели Remnawave, например https://panel.example.com.",
            widget="url",
            step="panel",
            env="REMNAWAVE_BASE_URL",
            required=True,
        ),
    )
    token: PlainSecret = Field(
        None,
        json_schema_extra=_install(
            "API-токен",
            "panel",
            20,
            "Создайте в панели Remnawave в разделе API-токенов.",
            step="panel",
            env="REMNAWAVE_API_TOKEN",
            required=True,
        ),
    )
    webhook_secret: WebhookSecret = Field(
        None,
        json_schema_extra=_install(
            "Секрет вебхука",
            "panel",
            30,
            "Как WEBHOOK_SECRET_HEADER в панели. Необязательно.",
            step="panel",
            env="REMNAWAVE_WEBHOOK_SECRET",
        ),
    )
    subscription_hosts: Annotated[
        list[Hostname], BeforeValidator(split_words), AfterValidator(unique)
    ] = Field(
        default_factory=list,
        json_schema_extra=_install(
            "Домены подписок",
            "panel",
            40,
            "Через запятую, например sub.example.com. Пусто: домен из ответа панели.",
        ),
    )
    node_uuids: Annotated[list[UUID], BeforeValidator(split_words), AfterValidator(unique)] = Field(
        default_factory=list,
        json_schema_extra=_install(
            "UUID нод", "panel", 50, "Через запятую. Пусто: все ноды панели."
        ),
    )
    external_squad: Annotated[UUID | None, BeforeValidator(blank_to_none)] = Field(
        None,
        json_schema_extra=_install(
            "Внешний сквад",
            "panel",
            60,
            "UUID внешнего сквада для пользователей бота. Необязательно.",
        ),
    )


def _pair(first: object, second: object, field: str, message: str, present: str) -> None:
    if first is not None and second is None:
        raise _missing(field, message, present)


class PlategaKeys(_Group):
    merchant_id: Annotated[UUID | None, BeforeValidator(blank_to_none)] = Field(
        None,
        json_schema_extra=_install(
            "Platega: Merchant ID",
            "merchant",
            10,
            step="payments",
            env="PLATEGA_MERCHANT_ID",
        ),
    )
    secret: PlainSecret = Field(
        None,
        json_schema_extra=_install(
            "Platega: секрет", "merchant", 11, step="payments", env="PLATEGA_SECRET"
        ),
    )

    @model_validator(mode="after")
    def _coherent(self) -> PlategaKeys:
        _pair(self.merchant_id, self.secret, "secret", "Укажите секрет Platega.", "merchant_id")
        _pair(
            self.secret, self.merchant_id, "merchant_id", "Укажите Merchant ID Platega.", "secret"
        )
        return self


class CryptoBotKeys(_Group):
    token: PlainSecret = Field(
        None,
        json_schema_extra=_install(
            "CryptoBot: токен",
            "merchant",
            20,
            "Токен приложения Crypto Pay.",
            step="payments",
            env="CRYPTOBOT_TOKEN",
        ),
    )
    environment: Literal["mainnet", "testnet"] = Field(
        "mainnet",
        json_schema_extra=_install(
            "CryptoBot: сеть",
            "merchant",
            21,
            "Токен должен быть из приложения этой сети.",
            step="payments",
            env="CRYPTOBOT_ENVIRONMENT",
        ),
    )


class HeleketKeys(_Group):
    merchant_id: Annotated[UUID | None, BeforeValidator(blank_to_none)] = Field(
        None,
        json_schema_extra=_install(
            "Heleket: Merchant ID", "merchant", 30, env="HELEKET_MERCHANT_ID"
        ),
    )
    api_key: PlainSecret = Field(
        None,
        json_schema_extra=_install("Heleket: API-ключ", "merchant", 31, env="HELEKET_API_KEY"),
    )

    @model_validator(mode="after")
    def _coherent(self) -> HeleketKeys:
        _pair(self.merchant_id, self.api_key, "api_key", "Укажите API-ключ Heleket.", "merchant_id")
        _pair(
            self.api_key, self.merchant_id, "merchant_id", "Укажите Merchant ID Heleket.", "api_key"
        )
        return self


class MerchantInstall(_Group):
    platega: PlategaKeys = PlategaKeys()
    cryptobot: CryptoBotKeys = CryptoBotKeys()
    heleket: HeleketKeys = HeleketKeys()


def _group_id(value: int) -> int:
    if value >= 0:
        raise fail("group_id", "ID группы отрицательный, например -1001234567890.")
    return value


class SupportBotInstall(_Group):
    token: BotToken = Field(
        None,
        json_schema_extra=_install(
            "Токен бота поддержки", "support_bot", 10, "Отдельный бот из @BotFather."
        ),
    )
    group_id: Annotated[
        int | None, BeforeValidator(blank_to_none), AfterValidator(optional(_group_id))
    ] = Field(
        None,
        json_schema_extra=_install(
            "ID группы поддержки",
            "support_bot",
            20,
            "Группа с темами, куда бот поддержки пересылает обращения.",
        ),
    )

    @model_validator(mode="after")
    def _coherent(self) -> SupportBotInstall:
        _pair(self.token, self.group_id, "group_id", "Укажите ID группы поддержки.", "token")
        _pair(self.group_id, self.token, "token", "Укажите токен бота поддержки.", "group_id")
        return self


class WebLogin(_Group):
    login: Annotated[str, AfterValidator(text(64))] = Field(
        "admin",
        min_length=1,
        json_schema_extra=_install("Логин", "web_login", 10, env="PANEL_LOGIN"),
    )
    password: Password = Field(
        None,
        json_schema_extra=_install(
            "Новый пароль",
            "web_login",
            20,
            "Не короче 12 символов. Пусто: пароль не меняется.",
            env="PANEL_PASSWORD",
        ),
    )


class InstallSettings(_Group):
    """Settings of one standalone install; hosted has none of them (plan 5.2)."""

    telegram: TelegramInstall = TelegramInstall()
    panel: PanelInstall = PanelInstall()
    merchant: MerchantInstall = MerchantInstall()
    support_bot: SupportBotInstall = SupportBotInstall()
    web_login: WebLogin = WebLogin()
    maintenance: bool = Field(
        False,
        json_schema_extra=_install(
            "Техработы", "maintenance", 10, "Бот отвечает, что идут техработы, и не продаёт."
        ),
    )


class StandaloneSettings(_Group):
    """Everything the standalone settings screen edits: `shop.*` and `install.*` (plan 5.1)."""

    shop: ShopSettings = ShopSettings()
    install: InstallSettings = InstallSettings()
