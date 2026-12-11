"""Ошибки ядра и портов (план 3.1, spec 8.5).

`DomainError` это ожидаемый отказ операции: ядро показывает пользователю его текст, веб отвечает
кодом `status`. Подклассы задают код и статус по умолчанию, чтобы реализации портов standalone
и hosted отказывали одинаково. `TemporaryFailure` не наследует `DomainError`: её не показывают
пользователю и не гасят, она доходит до botgate, и вебхук отвечает 500 (spec 4.5, 8.5).
"""

from __future__ import annotations

from datetime import datetime

from .models import FieldError


class DomainError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        status: int = 409,
        retryable: bool = False,
        next_action: str = "refresh",
    ):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status
        self.retryable, self.next_action = retryable, next_action


class NotFound(DomainError):
    """Записи нет или она чужая: ядро не различает эти случаи (spec 8.2)."""

    def __init__(self, message: str = "Не найдено.", code: str = "not_found"):
        super().__init__(code, message, 404, next_action="back")


class Forbidden(DomainError):
    """Действие не разрешено этому пользователю: бан, чужой платёж или кнопка (spec 8.2)."""

    def __init__(self, message: str = "Действие недоступно.", code: str = "forbidden"):
        super().__init__(code, message, 403, next_action="back")


class InvalidInput(DomainError):
    """Пользователь ввёл неверное значение: промокод, почта, реквизиты (spec 4.14)."""

    def __init__(self, message: str, code: str = "invalid_input"):
        super().__init__(code, message, 400, next_action="back")


class SettingsInvalid(DomainError):
    """Настройки не прошли проверку схемы; ошибки по полям (план 5.2, 5.6)."""

    def __init__(self, errors: tuple[FieldError, ...] | list[FieldError]):
        self.errors = tuple(errors)
        super().__init__(
            "settings_invalid", "Настройки не сохранены: проверьте поля.", 400, next_action="back"
        )


class Conflict(DomainError):
    """Операция противоречит текущему состоянию: заявка уже в работе, обращение закрыто."""

    def __init__(self, message: str, code: str = "conflict"):
        super().__init__(code, message, 409)


class Stale(Conflict):
    """Запись или расчёт изменились после показа; ничего не записано (план 3.5, spec 4.5)."""

    def __init__(
        self,
        message: str = "Данные изменились. Обновите экран и попробуйте снова.",
        code: str = "stale",
    ):
        super().__init__(message, code)


class TermsRequired(Conflict):
    """Пользователь не принял текущие условия соглашения и политики (spec 8.6, «Согласие»)."""

    def __init__(self, message: str = "Сначала примите условия.", code: str = "terms_required"):
        super().__init__(message, code)


class SalesClosed(Conflict):
    """Витрина сейчас не продаёт: причины из `SalesStatus.reasons` (spec 4.4, 8.5)."""

    def __init__(
        self,
        reasons: tuple[str, ...] = (),
        message: str = "Продажи временно недоступны.",
        code: str = "sales_closed",
    ):
        self.reasons = tuple(reasons)
        super().__init__(message, code)


class InsufficientFunds(Conflict):
    """Не хватает основного или реферального баланса; `shortfall_kop` сколько не хватает (spec 4.13, 4.14)."""

    def __init__(
        self,
        shortfall_kop: int,
        message: str = "Недостаточно средств на балансе.",
        code: str = "insufficient_funds",
    ):
        if type(shortfall_kop) is not int or shortfall_kop <= 0:
            raise ValueError("shortfall_kop должен быть положительным целым числом копеек")
        self.shortfall_kop = shortfall_kop
        super().__init__(message, code)


class LimitReached(DomainError):
    """Превышен лимит: сообщения в поддержку, попытки привязки, число обращений (spec 4.10, 8.7)."""

    def __init__(
        self,
        message: str = "Слишком много попыток. Попробуйте позже.",
        code: str = "limit_reached",
        retry_at: datetime | None = None,
    ):
        if retry_at is not None and retry_at.tzinfo is None:
            raise ValueError("retry_at должен быть с часовым поясом")
        self.retry_at = retry_at
        super().__init__(code, message, 429, retryable=True, next_action="wait")


class TemporaryFailure(Exception):
    """Временная ошибка БД, очереди или сети: обновление нужно повторить (spec 4.5, 8.5).

    Ядро её не гасит. hosted отдаёт её botgate, вебхук отвечает 500, и Telegram повторяет
    обновление. Операции портов идемпотентны, поэтому повтор безопасен.
    """

    def __init__(
        self,
        message: str = "Временная ошибка, повторите позже.",
        *,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.message, self.retry_after = message, retry_after


def missing():
    """The not-found error the engine raises (moved from the old `errors` alias module)."""
    return DomainError("not_found", "Страница не найдена.", 404, next_action="back")
