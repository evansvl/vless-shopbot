"""Очередь операций: модель, порт и формат JSON без SQL и Flask.

Общая для standalone и hosted: веб-админка standalone и кабинет vpn.supply зовут те же три
метода `OperationsQueue` и отдают ответ, который строят функции этого модуля.
"""

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

from .errors import DomainError

KINDS = ("job", "order", "payment_event", "provider_operation", "delivery", "checkout")
KIND_LABELS = {
    "job": "Фоновая задача",
    "order": "Заказ",
    "payment_event": "Платёжное событие",
    "provider_operation": "Операция провайдера",
    "delivery": "Доставка уведомления",
    "checkout": "Оплата в боте",
}
STATE_LABELS = {
    "review": "на проверке",
    "manual_review": "на проверке",
    # A fulfilled checkout is listed only while it is held for review (refund or chargeback).
    "fulfilled": "на проверке",
    "blocked": "остановлено",
    "failed": "ошибка",
    "pending": "ждёт обработки",
    "reconciliation_required": "нужна сверка",
    "paid": "оплачено, доступ не выдан",
    "provisioning": "выдача доступа",
    "creating": "создание счёта",
    "unknown": "результат неизвестен",
    "outcome_unknown": "результат неизвестен",
}
# One filter option per label: several raw states read the same to the owner.
STATE_GROUPS = tuple(
    (label, tuple(state for state, other in STATE_LABELS.items() if other == label))
    for label in dict.fromkeys(STATE_LABELS.values())
)
PAGE_LIMIT = 50
COMMENT_LIMIT = 500
SHORT_ID_LENGTH = 6
SINCE_ERROR = (
    "Время в фильтре указано неверно. Нужен формат ISO 8601, например 2026-11-30T10:00:00Z."
)


def short_id(identifier):
    return identifier[:SHORT_ID_LENGTH]


def age_label(seconds):
    if seconds < 3600:
        return f"{seconds // 60} мин"
    if seconds < 48 * 3600:
        return f"{seconds // 3600} ч"
    return f"{seconds // 86400} дн."


def _invalid(message):
    return DomainError("operations_filter_invalid", message, 400, next_action="back")


def _utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(frozen=True)
class OperationRecord:
    kind: str
    id: str
    state: str
    created_at: datetime
    details: tuple[tuple[str, str], ...] = ()
    hint: str = ""
    token: str | None = None
    can_resolve: bool = False
    # Out of the queue because it was marked «Решено» and has not changed since.
    resolved: bool = False

    @property
    def short_id(self):
        return short_id(self.id)

    @property
    def sort_key(self):
        """Newest first; the key breaks ties so a cursor never skips or repeats a record."""
        return (-_utc(self.created_at).timestamp(), self.kind + ":" + self.id)


@dataclass(frozen=True)
class ResolutionEntry:
    actor: str
    actor_label: str
    at: datetime
    comment: str
    kind: str
    id: str


@dataclass(frozen=True)
class OperationDetail:
    record: OperationRecord
    checked_at: datetime
    journal: tuple[ResolutionEntry, ...] = ()


@dataclass(frozen=True)
class OperationsPage:
    records: tuple[OperationRecord, ...]
    counts: Mapping[str, int]
    checked_at: datetime
    next_cursor: str | None = None
    # More records match than the queue can list at once: narrow the filter.
    truncated: bool = False
    recent: tuple[ResolutionEntry, ...] = ()


def encode_cursor(record):
    raw = _utc(record.created_at).isoformat() + "|" + record.kind + ":" + record.id
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor):
    """Returns the sort key of the last record on the previous page."""
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        moment, key = raw.split("|", 1)
        kind, identifier = key.split(":", 1)
        if kind not in KINDS or not identifier:
            raise ValueError(key)
        return (-_utc(datetime.fromisoformat(moment)).timestamp(), key)
    except (ValueError, OverflowError, binascii.Error, UnicodeDecodeError):
        raise _invalid("Ссылка на страницу списка устарела. Откройте список заново.") from None


@dataclass(frozen=True)
class OperationFilter:
    kinds: tuple[str, ...] = ()
    states: tuple[str, ...] = ()
    since: datetime | None = None
    cursor: str | None = None
    limit: int = PAGE_LIMIT

    def __post_init__(self):
        for kind in self.kinds:
            if kind not in KINDS:
                raise _invalid(f"Неизвестный вид записи: {kind}.")
        for state in self.states:
            if state not in STATE_LABELS:
                raise _invalid(f"Неизвестное состояние записи: {state}.")
        if self.since is not None:
            try:
                object.__setattr__(self, "since", _utc(self.since))
            except OverflowError:
                raise _invalid(SINCE_ERROR) from None
        if type(self.limit) is not int or not 1 <= self.limit <= PAGE_LIMIT:
            raise _invalid(f"Размер страницы должен быть от 1 до {PAGE_LIMIT}.")
        if self.cursor is not None:
            decode_cursor(self.cursor)

    def matches(self, record):
        return (
            (not self.kinds or record.kind in self.kinds)
            and (not self.states or record.state in self.states)
            and (self.since is None or _utc(record.created_at) >= self.since)
        )


@dataclass(frozen=True)
class Resolution:
    kind: str
    id: str
    token: str
    actor: int | str
    comment: str = field(default="")

    def __post_init__(self):
        if self.kind not in KINDS:
            raise DomainError("not_found", "Запись не найдена.", 404, next_action="back")
        if not isinstance(self.id, str) or not 1 <= len(self.id) <= 64:
            raise DomainError("not_found", "Запись не найдена.", 404, next_action="back")
        if not isinstance(self.token, str) or not 1 <= len(self.token) <= 128:
            raise DomainError(
                "operation_review_stale",
                "Запись изменилась. Обновите очередь и проверьте её заново.",
                409,
            )
        comment = (self.comment or "").strip()
        if len(comment) > COMMENT_LIMIT:
            raise DomainError(
                "operation_comment_too_long",
                f"Комментарий длиннее {COMMENT_LIMIT} символов. Сократите его.",
                400,
                next_action="back",
            )
        object.__setattr__(self, "comment", comment)


class OperationsQueue(Protocol):
    def list(self, filter: OperationFilter) -> OperationsPage: ...

    def get(self, kind: str, id: str) -> OperationDetail | None: ...

    def resolve(self, resolution: Resolution) -> ResolutionEntry:
        """Closes the record or raises `operation_review_stale` and writes nothing."""
        ...


def paginate(records, filter):
    """One page of the matching records, newest first, and the cursor of the next one."""
    ordered = sorted(
        (record for record in records if filter.matches(record)), key=lambda r: r.sort_key
    )
    if filter.cursor is not None:
        after = decode_cursor(filter.cursor)
        ordered = [record for record in ordered if record.sort_key > after]
    page = tuple(ordered[: filter.limit])
    return page, encode_cursor(page[-1]) if len(ordered) > filter.limit else None


def _values(args, key):
    raw = args.getlist(key) if hasattr(args, "getlist") else args.get(key)
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    return tuple(
        dict.fromkeys(
            part.strip() for value in raw for part in str(value).split(",") if part.strip()
        )
    )


def parse_since(value):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except (ValueError, OverflowError):
        raise _invalid(SINCE_ERROR) from None


def parse_filter(args):
    """Filter from query arguments: kind and state as repeated or comma separated values."""
    limit = args.get("limit") or PAGE_LIMIT
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise _invalid(f"Размер страницы должен быть от 1 до {PAGE_LIMIT}.") from None
    return OperationFilter(
        kinds=_values(args, "kind"),
        states=_values(args, "state"),
        since=parse_since(args.get("since")),
        cursor=(args.get("cursor") or "").strip() or None,
        limit=limit,
    )


def since_param(moment):
    """`since` for a link: whole seconds rounded down, so the record itself stays in the list."""
    return _utc(moment).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def record_to_json(record, checked_at):
    age = max(0, int((_utc(checked_at) - _utc(record.created_at)).total_seconds()))
    return {
        "kind": record.kind,
        "kind_label": KIND_LABELS[record.kind],
        "id": record.id,
        "short_id": record.short_id,
        "state": record.state,
        "state_label": STATE_LABELS.get(record.state, record.state),
        "created_at": _utc(record.created_at).isoformat(),
        "age_seconds": age,
        "age_label": age_label(age),
        "details": [{"label": label, "value": value} for label, value in record.details],
        "hint": record.hint,
        "token": record.token,
        "can_resolve": record.can_resolve,
        "resolved": record.resolved,
    }


def entry_to_json(entry):
    return {
        "kind": entry.kind,
        "id": entry.id,
        "short_id": short_id(entry.id),
        "actor": entry.actor,
        "actor_label": entry.actor_label,
        "at": _utc(entry.at).isoformat(),
        "comment": entry.comment,
    }


def page_to_json(page):
    return {
        "records": [record_to_json(record, page.checked_at) for record in page.records],
        "counts": {kind: int(page.counts.get(kind, 0)) for kind in KINDS},
        "total": sum(int(page.counts.get(kind, 0)) for kind in KINDS),
        "next_cursor": page.next_cursor,
        "truncated": page.truncated,
        "checked_at": _utc(page.checked_at).isoformat(),
        "recent": [entry_to_json(entry) for entry in page.recent],
    }


def detail_to_json(detail):
    return {
        "record": record_to_json(detail.record, detail.checked_at),
        "journal": [entry_to_json(entry) for entry in detail.journal],
    }


def error_to_json(error):
    return {"error": error.message, "code": error.code}


def to_json(value, checked_at=None):
    """The API shape of any queue value; a bare record needs the moment its age counts from."""
    if isinstance(value, OperationsPage):
        return page_to_json(value)
    if isinstance(value, OperationDetail):
        return detail_to_json(value)
    if isinstance(value, ResolutionEntry):
        return {"resolution": entry_to_json(value)}
    if isinstance(value, DomainError):
        return error_to_json(value)
    if isinstance(value, OperationRecord) and checked_at is not None:
        return record_to_json(value, checked_at)
    raise TypeError(type(value).__name__)
