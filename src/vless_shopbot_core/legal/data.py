"""Bot data for the document templates (spec 8.6, "What is substituted").

`LegalData` is exactly what a template sees: its keys match the JSON data of the preview and the
owner's sample (`from_mapping`, `to_mapping`). There is no seller data here and there must not be:
no name, no tax number, no email (spec 8.6, plan 10.8).

`LegalData.build` assembles the data from bot settings following spec 8.4, 8.6, 4.13 and 4.14:
the main balance and the withdrawal count as enabled for documents while the feature is on or
users still hold money on those accounts; button texts are printed without emoji and markup.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, fields
from decimal import Decimal, InvalidOperation
from typing import Any

# User payment methods in the order of the owner's sample (spec 8.6).
PAYMENT_METHODS: dict[str, str] = {
    "card": "банковские карты",
    "sbp": "СБП",
    "stars": "звёзды Telegram",
    "crypto": "криптовалюта",
}
# Referral reward withdrawal methods (spec 4.14, models.PayoutMethod).
WITHDRAWAL_METHODS = ("sbp", "card", "usdt_trc20", "ton")
_CRYPTO_WITHDRAWAL = ("usdt_trc20", "ton")

Percent = int | str | Decimal


class LegalDataError(ValueError):
    """The data does not fit the template: an implementation error, not a user error."""


@dataclass(frozen=True)
class Features:
    """Features enabled for documents; conditional sections depend on them (spec 8.6)."""

    main_balance: bool = False
    promo_codes: bool = False
    device_limit: bool = False
    referral: bool = False
    referral_withdrawal: bool = False
    crypto_withdrawal: bool = False


@dataclass(frozen=True)
class WithdrawalLine:
    """One withdrawal method line: «по СБП или на банковскую карту: от 1000 ₽»."""

    name: str
    min: int | str  # rubles; with kopecks as a string, «1000,50»


@dataclass(frozen=True)
class Referral:
    """Referral settings as printed. Percents become canonical `Decimal` values, so 10,
    Decimal("10") and Decimal("10.0") give the same text; trailing zero levels are dropped."""

    levels: tuple[Decimal, ...] = (Decimal(0),)  # percent per level, one to three (spec 4.14)
    welcome_percent: Decimal = Decimal(0)
    bonus_cap: Decimal = Decimal(0)  # share of a payment that bonuses may cover, percent
    withdrawal: tuple[WithdrawalLine, ...] = ()
    withdrawal_details: tuple[str, ...] = ()  # payout details collected, for the policy

    def __post_init__(self) -> None:
        levels = [_percent(p) for p in self.levels]
        while len(levels) > 1 and levels[-1] == 0:
            levels.pop()
        object.__setattr__(self, "levels", tuple(levels))
        object.__setattr__(self, "welcome_percent", _percent(self.welcome_percent))
        object.__setattr__(self, "bonus_cap", _percent(self.bonus_cap))
        if levels and levels[0] == 0 and any(levels[1:]):
            raise LegalDataError(
                "referral.levels: у первого уровня 0%, а у следующих нет. "
                "Задайте процент первого уровня или обнулите остальные."
            )


@dataclass(frozen=True)
class Labels:
    """Bot section names: button texts without emoji and markup (spec 8.6)."""

    instruction: str
    buy: str
    balance: str
    referral: str
    support: str
    documents: str
    subscriptions: str
    history: str | None = None  # None: no "operation history", the point is not printed
    link_account: str | None = None  # None: no "link account" (withdrawal is off)


@dataclass(frozen=True)
class LegalData:
    brand: str
    bot_url: str
    clients: tuple[str, ...]
    payment_methods: tuple[str, ...]
    refund_hours: int
    hosted: bool
    features: Features
    referral: Referral
    labels: Labels
    periods_days: tuple[int, ...]
    expiry_in_main_menu: bool
    month_30_days: bool
    balance_enabled: bool  # top-ups are possible now, not only leftovers (spec 4.13)
    withdrawal_enabled: bool  # withdrawal is on now, not only leftovers (spec 4.14)
    # The referral program is running. False with `features.referral`: the program is finished,
    # the section stays only for the referral balance leftovers (spec 4.14, 8.6).
    referral_enabled: bool = True

    def __post_init__(self) -> None:
        _check_strings(self)
        f, ref = self.features, self.referral
        if not self.brand.strip():
            raise LegalDataError("Без бренда документы не публикуются (spec 8.6)")
        if not self.bot_url.startswith("https://t.me/"):
            raise LegalDataError("bot_url: нужна ссылка вида https://t.me/<username>")
        for name in ("clients", "payment_methods", "periods_days"):
            if not getattr(self, name):
                raise LegalDataError(f"{name}: пустой список")
        if any(d <= 0 for d in self.periods_days):
            raise LegalDataError("periods_days: сроки должны быть положительными")
        if self.refund_hours <= 0:
            raise LegalDataError("refund_hours: срок должен быть положительным")
        if not 1 <= len(ref.levels) <= 3:
            raise LegalDataError("referral.levels: от одного до трёх уровней")
        if any(not 0 <= p <= 100 for p in (*ref.levels, ref.welcome_percent, ref.bonus_cap)):
            raise LegalDataError("referral: проценты от 0 до 100")
        if self.balance_enabled and not f.main_balance:
            raise LegalDataError("balance_enabled без features.main_balance")
        if self.withdrawal_enabled and not f.referral_withdrawal:
            raise LegalDataError("withdrawal_enabled без features.referral_withdrawal")
        if f.referral_withdrawal:
            if not f.referral:
                raise LegalDataError("features.referral_withdrawal без features.referral")
            if not ref.withdrawal or not ref.withdrawal_details:
                raise LegalDataError("Вывод включён, а способов или реквизитов нет")
            if self.labels.link_account is None:
                raise LegalDataError("Вывод включён, а labels.link_account нет")
        if f.crypto_withdrawal and not f.referral_withdrawal:
            raise LegalDataError("features.crypto_withdrawal без features.referral_withdrawal")
        if f.referral and not self.referral_enabled:
            if not f.referral_withdrawal or self.withdrawal_enabled:
                raise LegalDataError(
                    "Рефералка выключена: раздел остаётся только для вывода остатков"
                )
            if any(ref.levels) or ref.welcome_percent:
                raise LegalDataError("Рефералка выключена, а проценты заданы")

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> LegalData:
        """From a dict keyed as the preview JSON data; an unknown key is an error."""
        known = {f.name for f in fields(cls)}
        if extra := set(raw) - known:
            raise LegalDataError(f"Неизвестные ключи: {', '.join(sorted(extra))}")
        ref = dict(raw["referral"])
        referral = Referral(
            levels=tuple(ref["levels"]),
            welcome_percent=ref["welcome_percent"],
            bonus_cap=ref["bonus_cap"],
            withdrawal=tuple(WithdrawalLine(**line) for line in ref["withdrawal"]),
            withdrawal_details=tuple(ref["withdrawal_details"]),
        )
        values = dict(raw)
        values.update(
            features=Features(**raw["features"]),
            referral=referral,
            labels=Labels(**raw["labels"]),
            clients=tuple(raw["clients"]),
            payment_methods=tuple(raw["payment_methods"]),
            periods_days=tuple(raw["periods_days"]),
        )
        return cls(**values)

    def to_mapping(self) -> dict[str, Any]:
        """Back to a JSON-ready dict: lists instead of tuples, percents as int or string."""
        return _plain(asdict(self))

    @classmethod
    def build(
        cls,
        *,
        brand: str,
        bot_username: str,
        clients: Iterable[str],
        periods_days: Iterable[int],
        payment_methods: Iterable[str],
        labels: Labels,
        refund_hours: int = 24,
        hosted: bool = False,
        show_expiry: bool = True,
        promo_codes: bool = False,
        device_limit: bool = False,
        balance_enabled: bool = False,
        balance_leftovers: bool = False,
        referral_enabled: bool = False,
        referral_levels: Iterable[Percent] = (10,),
        welcome_percent: Percent = 0,
        bonus_cap: Percent = 0,
        withdrawal_enabled: bool = False,
        withdrawal_leftovers: bool = False,
        withdrawal_min_kop: Mapping[str, int] | None = None,
    ) -> LegalData:
        """Data from bot settings (spec 8.4, 8.6).

        `payment_methods` are codes from `PAYMENT_METHODS`; `withdrawal_min_kop` holds the minimum
        per enabled withdrawal method (`referrals.withdrawal.min_kop`). `*_leftovers`: bot users
        still hold money on the main or the referral balance, or withdrawal requests are pending.
        """
        methods = dict(withdrawal_min_kop or {})
        if unknown := set(methods) - set(WITHDRAWAL_METHODS):
            raise LegalDataError(f"Неизвестные способы вывода: {', '.join(sorted(unknown))}")
        pay = list(payment_methods)
        if unknown := set(pay) - set(PAYMENT_METHODS):
            raise LegalDataError(f"Неизвестные способы оплаты: {', '.join(sorted(unknown))}")
        # Rules for money on the referral balance stay while the money is there (spec 4.14, 8.6),
        # even after the referral program or the withdrawal has been switched off.
        withdrawal_now = referral_enabled and withdrawal_enabled
        withdrawal = withdrawal_now or withdrawal_leftovers
        days = tuple(sorted(set(periods_days)))
        return cls(
            brand=brand.strip(),
            bot_url=f"https://t.me/{bot_username.removeprefix('@')}",
            clients=tuple(clients),
            payment_methods=tuple(name for code, name in PAYMENT_METHODS.items() if code in pay),
            refund_hours=refund_hours,
            hosted=hosted,
            features=Features(
                main_balance=balance_enabled or balance_leftovers,
                promo_codes=promo_codes,
                device_limit=device_limit,
                referral=referral_enabled or withdrawal,
                referral_withdrawal=withdrawal,
                crypto_withdrawal=withdrawal and any(m in methods for m in _CRYPTO_WITHDRAWAL),
            ),
            referral=Referral(
                levels=tuple(referral_levels) if referral_enabled else (0,),
                welcome_percent=welcome_percent if referral_enabled else 0,
                bonus_cap=bonus_cap,
                withdrawal=withdrawal_lines(methods) if withdrawal else (),
                withdrawal_details=withdrawal_details(methods) if withdrawal else (),
            ),
            labels=labels if withdrawal else _without_link_account(labels),
            periods_days=days,
            expiry_in_main_menu=show_expiry,
            month_30_days=any(d % 30 == 0 for d in days),
            balance_enabled=balance_enabled,
            withdrawal_enabled=withdrawal_now,
            referral_enabled=referral_enabled,
        )


def button_label(text: str) -> str:
    """A bot button text as a section name: «💬 Поддержка» becomes «Поддержка» (spec 8.6).

    Drops HTML markup, custom emoji (`<tg-emoji>` with its fallback character) and emoji.
    """
    text = re.sub(r"<tg-emoji\b[^>]*>.*?</tg-emoji>", "", text, flags=re.S | re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    kept = "".join(ch for ch in text if not _is_emoji_part(ch))
    return " ".join(kept.split())


def withdrawal_lines(min_kop: Mapping[str, int]) -> tuple[WithdrawalLine, ...]:
    """Withdrawal methods with minimums in the sample order. SBP with card and USDT with TON
    share one line when their minimum is the same: «по СБП или на банковскую карту: от 1000 ₽»."""
    groups = (
        ("sbp", "по СБП", "card", "на банковскую карту", "по СБП или на банковскую карту"),
        (
            "usdt_trc20",
            "в криптовалюте USDT (сеть TRC20)",
            "ton",
            "в криптовалюте TON",
            "в криптовалюте USDT (сеть TRC20) или TON",
        ),
    )
    lines: list[WithdrawalLine] = []
    for a, a_name, b, b_name, both in groups:
        if a in min_kop and b in min_kop and min_kop[a] == min_kop[b]:
            lines.append(WithdrawalLine(both, _rubles(min_kop[a])))
            continue
        for code, name in ((a, a_name), (b, b_name)):
            if code in min_kop:
                lines.append(WithdrawalLine(name, _rubles(min_kop[code])))
    return tuple(lines)


def withdrawal_details(methods: Iterable[str]) -> tuple[str, ...]:
    """Payout details collected, for the policy: «…, адрес кошелька USDT (TRC20) или TON»."""
    chosen = set(methods)
    out = []
    if "sbp" in chosen:
        out.append("номер телефона и банк для СБП")
    if "card" in chosen:
        out.append("номер карты")
    wallets = [w for code, w in (("usdt_trc20", "USDT (TRC20)"), ("ton", "TON")) if code in chosen]
    if wallets:
        # As in the sample: «адрес кошелька USDT (TRC20)» and «TON» go last, joined by «или».
        out.append(f"адрес кошелька {wallets[0]}")
        out.extend(wallets[1:])
    return tuple(out)


def format_percent(value: Decimal) -> str:
    """A percent as printed in documents: 10 gives «10», 2.5 gives «2,5»."""
    return format(_percent(value), "f").replace(".", ",")


def _percent(value: Percent) -> Decimal:
    if isinstance(value, (bool, float)):
        raise LegalDataError("Процент задаётся целым числом, строкой или Decimal")
    try:
        number = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        raise LegalDataError(f"Процент не число: {value!r}") from None
    if not number.is_finite():
        raise LegalDataError(f"Процент не число: {value!r}")
    # Canonical form without trailing zeros and without an exponent: Decimal("10.0") gives 10.
    return Decimal(format(number.normalize(), "f"))


def _rubles(kop: int) -> int | str:
    if kop <= 0:
        raise LegalDataError("Минимум вывода должен быть положительным")
    rub, rest = divmod(kop, 100)
    return rub if not rest else f"{rub},{rest:02d}"


def _without_link_account(labels: Labels) -> Labels:
    values = asdict(labels)
    values["link_account"] = None
    return Labels(**values)


def _is_emoji_part(ch: str) -> bool:
    code = ord(ch)
    return (
        unicodedata.category(ch) == "So"
        or 0x1F3FB <= code <= 0x1F3FF  # skin tone modifiers
        or code in (0x200D, 0x20E3, 0xFE0E, 0xFE0F)  # joiner, keycap, variation selectors
    )


def _check_strings(value: Any, path: str = "") -> None:
    """Substitutions go into line-based markup: a line break in the data would break sections."""
    if isinstance(value, str):
        if any(unicodedata.category(ch) in ("Cc", "Zl", "Zp") for ch in value):
            raise LegalDataError(f"{path or 'значение'}: управляющие символы и переводы строк")
    elif isinstance(value, tuple):
        for i, item in enumerate(value):
            _check_strings(item, f"{path}[{i}]")
    elif hasattr(value, "__dataclass_fields__"):
        for f in fields(value):
            _check_strings(getattr(value, f.name), f"{path}.{f.name}" if path else f.name)


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else str(value)
    return value


__all__ = [
    "PAYMENT_METHODS",
    "WITHDRAWAL_METHODS",
    "Features",
    "Labels",
    "LegalData",
    "LegalDataError",
    "Referral",
    "WithdrawalLine",
    "button_label",
    "format_percent",
    "withdrawal_details",
    "withdrawal_lines",
]
