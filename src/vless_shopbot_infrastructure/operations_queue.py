"""Очередь операций standalone: `OperationsQueue` поверх снимка монитора и отметок «Решено».

«Решено» не трогает деньги и доступ. Оно пишет отметку с привязкой к текущему виду записи и строку
журнала `audit`: запись уходит из очереди и возвращается, если её состояние изменится.
"""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from shop_bot.port.models import Checkout
from sqlalchemy import select
from vless_shopbot_core.errors import DomainError, missing
from vless_shopbot_core.operations import (
    KINDS,
    OperationDetail,
    OperationFilter,
    OperationRecord,
    OperationsPage,
    ResolutionEntry,
    paginate,
)

from .db import (
    Account,
    Audit,
    Inbox,
    Job,
    Notification,
    NotificationDelivery,
    Order,
    ProviderOperation,
    Setting,
)
from .operational_monitor import (
    ENTITIES,
    OperationalMonitor,
    checkout_review_token,
    checkout_since,
    delivery_review_token,
    inbox_review_token,
    job_review_token,
    order_review_token,
    provider_review_token,
)
from .staff_permissions import StaffPermissions

# The queue lists at most this many records at once, like the monitor snapshot.
QUEUE_SIZE = 200
RECENT_SHOWN = 10
JOURNAL_SHOWN = 20
ACTIONS = {
    "job": "job_reviewed",
    "order": "order_reviewed",
    "payment_event": "payment_event_reviewed",
    "provider_operation": "provider_operation_reviewed",
    "delivery": "notification_delivery_reviewed",
    "checkout": "checkout_reviewed",
}
KIND_BY_ACTION = {action: kind for kind, action in ACTIONS.items()}
MARKERS = {
    "job": "job-review:",
    "order": "order-review:",
    "payment_event": "inbox-review:",
    "provider_operation": "op-review:",
    "delivery": "delivery-review:",
    "checkout": "checkout-review:",
}
RESOLVED_HINT = "Запись отмечена решённой. Она вернётся в очередь, если её состояние изменится."
LEFT_HINT = "Запись сейчас не в очереди: её состояние изменилось после решения."


def review_token(binding):
    """The version token of a marker's binding, computed like every `*_review_token`."""
    return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()


def _stale():
    return DomainError(
        "operation_review_stale",
        "Запись изменилась. Обновите очередь и проверьте её заново.",
        409,
    )


def _utc(value):
    return value.replace(tzinfo=value.tzinfo or UTC)


def _money_minor(amount_minor, currency):
    return f"{Decimal(amount_minor) / 100:.2f} {currency}"


class StandaloneOperationsQueue:
    """The queue as one staff member sees it: reads and «Решено» need `operations_manage`."""

    def __init__(self, admin, viewer):
        self.admin, self.db, self.viewer = admin, admin.db, viewer
        # Only the snapshot is used: it needs no settings.
        self.monitor = OperationalMonitor(self.db, None)

    def _require(self, session, actor=None):
        StaffPermissions(self.admin.accounts).require_in(
            session, self.viewer if actor is None else actor, "operations_manage", bot=True
        )

    @staticmethod
    def _record(item):
        return OperationRecord(
            kind=item["kind"],
            id=item["reference"],
            state=item["state"],
            created_at=datetime.fromisoformat(item["since"]),
            hint=item["reason"],
            token=item["ack_token"],
            can_resolve=bool(item["can_acknowledge"]),
        )

    @staticmethod
    def _details(session, item):
        kind, reference = item["kind"], item["reference"]
        pairs = [("Полный id", reference)]
        if item["order_id"] and item["order_id"] != reference:
            pairs.append(("Заказ", item["order_id"]))
        pairs.append(("Код состояния", item["state"]))
        if kind == "job" and (job := session.get(Job, reference)):
            pairs += [
                ("Тип задачи", job.kind),
                ("Попыток", job.attempts),
                ("Последняя ошибка", job.last_error),
            ]
        elif kind == "order" and (order := session.get(Order, reference)):
            pairs += [("Сумма", f"{order.amount} {order.currency}"), ("Подписка", order.subscription_id)]
        elif kind == "payment_event" and (event := session.get(Inbox, reference)):
            pairs += [
                ("Ключ события", event.event_key),
                ("Попыток", event.attempts),
                ("Последняя ошибка", event.last_error),
            ]
        elif kind == "provider_operation" and (operation := session.get(ProviderOperation, reference)):
            pairs += [("Терминал", operation.terminal), ("Номер у провайдера", operation.provider_id)]
        elif kind == "delivery" and (delivery := session.get(NotificationDelivery, reference)):
            # The recipient stays out: it is a customer's Telegram id or email.
            pairs += [
                ("Канал", delivery.channel),
                ("Попыток", delivery.attempts),
                ("Последняя ошибка", delivery.last_error),
            ]
        elif kind == "checkout" and (checkout := session.get(Checkout, reference)):
            pairs += [
                ("Провайдер", checkout.provider),
                ("Статус у провайдера", checkout.provider_status),
                ("Сумма", _money_minor(checkout.amount_minor, checkout.currency)),
                ("Попыток", checkout.attempts),
                ("Последняя ошибка", checkout.last_error),
            ]
        return tuple((label, str(value)) for label, value in pairs if value not in (None, ""))

    @staticmethod
    def _actor(session, actor_id):
        if actor_id is None:
            return "system", "Система"
        account = session.get(Account, actor_id)
        if account and account.telegram_username:
            label = "@" + account.telegram_username
        elif account and account.telegram_id:
            label = f"Telegram {account.telegram_id}"
        else:
            label = f"Аккаунт {actor_id}"
        return str(actor_id), label

    def _journal(self, session, limit, kind=None, identifier=None):
        query = select(Audit).order_by(Audit.created_at.desc(), Audit.id).limit(limit)
        if kind is None:
            query = query.where(Audit.action.in_(list(ACTIONS.values())))
        else:
            query = query.where(Audit.action == ACTIONS[kind], Audit.target == identifier)
        entries = []
        for audit in session.scalars(query):
            actor, label = self._actor(session, audit.actor_id)
            entries.append(
                ResolutionEntry(
                    actor=actor,
                    actor_label=label,
                    at=_utc(audit.created_at),
                    comment=audit.reason or "",
                    kind=KIND_BY_ACTION[audit.action],
                    id=audit.target,
                )
            )
        return tuple(entries)

    @staticmethod
    def _closed_record(session, kind, identifier):
        """A record out of the queue, as it is now: is the «Решено» marker still in force?"""
        entity = session.get(ENTITIES[kind], identifier)
        if entity is None:
            return None
        if kind == "job":
            since, token = entity.available_at, job_review_token(entity)
        elif kind == "order":
            since, token = entity.fulfilled_at or entity.created_at, order_review_token(entity)
        elif kind == "payment_event":
            since, token = entity.created_at, inbox_review_token(entity)
        elif kind == "provider_operation":
            order = session.get(Order, entity.order_id)
            since, token = order.created_at, provider_review_token(entity, order)
        elif kind == "delivery":
            notification = session.get(Notification, entity.notification_id)
            since, token = entity.available_at, delivery_review_token(entity, notification)
        else:
            since = session.scalar(select(checkout_since()).where(Checkout.id == identifier))
            token = checkout_review_token(entity)
        marker = session.get(Setting, MARKERS[kind] + identifier)
        binding = marker.value.get("binding") if marker and marker.value.get("version") == 1 else None
        resolved = binding is not None and review_token(binding) == token
        state = entity.status if kind == "order" else entity.state
        return OperationRecord(
            kind=kind,
            id=identifier,
            state=state,
            created_at=_utc(since),
            details=(("Полный id", identifier), ("Код состояния", state)),
            hint=RESOLVED_HINT if resolved else LEFT_HINT,
            token=token if resolved else None,
            resolved=resolved,
        )

    def _detail_in(self, session, kind, identifier):
        """(detail, in the queue now) or None: a record out of the queue needs a journal."""
        listed = self.monitor.keys_in(session, 1, kinds=(kind,), reference=identifier)
        journal = self._journal(session, JOURNAL_SHOWN, kind, identifier)
        rows = self.monitor.rows_in(session, listed["keys"], listed["moment"])
        if rows:
            record = replace(self._record(rows[0]), details=self._details(session, rows[0]))
        elif journal:
            record = self._closed_record(session, kind, identifier)
        else:
            record = None
        if record is None:
            return None
        return OperationDetail(record=record, checked_at=listed["moment"], journal=journal), bool(rows)

    def list(self, filter):
        with self.db.transaction() as session:
            self._require(session)
            listed = self.monitor.keys_in(
                session,
                QUEUE_SIZE,
                not_before=filter.since,
                newest_first=True,
                kinds=filter.kinds or None,
                states=filter.states or None,
            )
            # Only ids and times so far: paging happens before any per-record lookup.
            keys = [
                OperationRecord(kind=kind, id=identifier, state="", created_at=since)
                for kind, identifier, since in listed["keys"]
            ]
            shown, next_cursor = paginate(keys, OperationFilter(cursor=filter.cursor, limit=filter.limit))
            rows = self.monitor.rows_in(session, [(key.kind, key.id) for key in shown], listed["moment"])
            records = tuple(replace(self._record(row), details=self._details(session, row)) for row in rows)
            recent = self._journal(session, RECENT_SHOWN)
        counts = listed["counts"]
        matching = sum(counts[kind] for kind in filter.kinds or KINDS)
        return OperationsPage(
            records=records,
            counts=dict(counts),
            checked_at=listed["moment"],
            next_cursor=next_cursor,
            truncated=matching > len(keys),
            recent=recent,
        )

    def get(self, kind, id):
        """A record in the queue, or a closed one with its journal; None for anything else."""
        if kind not in KINDS or not isinstance(id, str) or not 1 <= len(id) <= 64:
            return None
        with self.db.transaction() as session:
            self._require(session)
            found = self._detail_in(session, kind, id)
        return found[0] if found else None

    def resolve(self, resolution):
        """Closes the record as `resolution.actor`; a stale token raises and writes nothing."""
        kind, identifier = resolution.kind, resolution.id
        with self.db.transaction() as session:
            self._require(session)
            found = self._detail_in(session, kind, identifier)
            exists = found is not None or session.get(ENTITIES[kind], identifier) is not None
        if not exists:
            raise missing()
        if found is None:
            raise _stale()  # it left the queue without anyone's «Решено»
        detail, queued = found
        if not queued:
            # Only a repeat of the «Решено» that closed it is answered, and it writes nothing.
            if detail.record.resolved and resolution.token == detail.record.token:
                return detail.journal[0]
            raise _stale()
        if not detail.record.can_resolve:
            raise DomainError(
                "operation_not_resolvable",
                "Эту запись нельзя закрыть вручную. Она уйдёт из очереди, когда операция завершится.",
                409,
            )
        acknowledge = {
            "job": self.admin.acknowledge_job,
            "order": self.admin.acknowledge_order,
            "payment_event": self.admin.acknowledge_payment_event,
            "provider_operation": self.admin.acknowledge_provider_operation,
            "delivery": self.admin.acknowledge_notification_delivery,
            "checkout": self.admin.acknowledge_checkout,
        }[kind]
        try:
            # Checks the queue condition and the token again under the record's lock.
            acknowledge(resolution.actor, identifier, resolution.token, resolution.comment)
        except DomainError as error:
            if error.code == "operation_review_stale":
                raise _stale() from None
            raise
        with self.db.transaction() as session:
            return self._journal(session, 1, kind, identifier)[0]
