"""Очередь проблемных операций и ограниченные по частоте предупреждения владельцу."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from shop_bot.integrations.payments import PROVIDERS
from shop_bot.port.models import Checkout, CheckoutEvent
from sqlalchemy import BigInteger, String, and_, case, cast, func, or_, select, text
from vless_shopbot_core.operations import KIND_LABELS, STATE_LABELS, age_label, since_param
from vless_shopbot_core.telegram_content import safe_url

from .db import (
    Account,
    Inbox,
    Job,
    Notification,
    NotificationDelivery,
    Order,
    Payment,
    ProviderOperation,
    Setting,
    Subscription,
    now,
)
from .notifications import NotificationService
from .staff_permissions import StaffPermissions, telegram_admin_ids


def provider_review_binding(operation, order):
    return {
        "operation_id": operation.id,
        "order_id": order.id,
        "operation_state": operation.state,
        "provider_id": operation.provider_id or "",
        "terminal": operation.terminal,
        "order_status": order.status,
        "environment": order.environment,
        "account_id": str(order.account_id),
        "amount": str(order.amount),
        "currency": order.currency,
    }


def provider_review_token(operation, order):
    return hashlib.sha256(
        json.dumps(provider_review_binding(operation, order), sort_keys=True).encode()
    ).hexdigest()


def provider_acknowledgeable_clause():
    return and_(
        ProviderOperation.state == "outcome_unknown",
        ProviderOperation.provider_id.is_(None),
        Order.status == "awaiting_payment",
        ~select(Payment.id).where(Payment.order_id == Order.id).correlate(Order).exists(),
    )


def provider_reviewed_clause():
    binding = {
        "operation_id": ProviderOperation.id,
        "order_id": Order.id,
        "operation_state": ProviderOperation.state,
        "provider_id": func.coalesce(ProviderOperation.provider_id, ""),
        "terminal": ProviderOperation.terminal,
        "order_status": Order.status,
        "environment": Order.environment,
        "account_id": cast(Order.account_id, String),
        "amount": cast(Order.amount, String),
        "currency": Order.currency,
    }
    return (
        select(Setting.key)
        .where(
            Setting.key == "op-review:" + ProviderOperation.id,
            Setting.value["version"].as_integer() == 1,
            provider_acknowledgeable_clause(),
            *(Setting.value["binding"][key].as_string() == value for key, value in binding.items()),
        )
        .correlate(ProviderOperation, Order)
        .exists()
    )


def _review_timestamp(value):
    if value is None:
        return ""
    elapsed = value - datetime(1970, 1, 1, tzinfo=UTC)
    return str((elapsed.days * 86400 + elapsed.seconds) * 1000000 + elapsed.microseconds)


def _sql_review_timestamp(column):
    """The SQL side of `_review_timestamp`: microseconds since the epoch, empty for NULL."""
    return func.coalesce(cast(cast(func.extract("epoch", column) * 1000000, BigInteger), String), "")


def delivery_review_binding(delivery, notification):
    return {
        "delivery_id": delivery.id,
        "notification_id": notification.id,
        "account_id": str(notification.account_id),
        "channel": delivery.channel,
        "recipient_hash": hashlib.sha256(delivery.recipient.encode()).hexdigest(),
        "state": delivery.state,
        "attempts": str(delivery.attempts),
        "last_error": delivery.last_error or "",
        "available_at": _review_timestamp(delivery.available_at),
        "delivered_at": _review_timestamp(delivery.delivered_at),
    }


def delivery_review_token(delivery, notification):
    return hashlib.sha256(
        json.dumps(delivery_review_binding(delivery, notification), sort_keys=True).encode()
    ).hexdigest()


def delivery_reviewed_clause():
    timestamp = _sql_review_timestamp
    binding = {
        "delivery_id": NotificationDelivery.id,
        "notification_id": Notification.id,
        "account_id": cast(Notification.account_id, String),
        "channel": NotificationDelivery.channel,
        "recipient_hash": func.encode(
            func.sha256(func.convert_to(NotificationDelivery.recipient, "UTF8")), "hex"
        ),
        "state": NotificationDelivery.state,
        "attempts": cast(NotificationDelivery.attempts, String),
        "last_error": func.coalesce(NotificationDelivery.last_error, ""),
        "available_at": timestamp(NotificationDelivery.available_at),
        "delivered_at": timestamp(NotificationDelivery.delivered_at),
    }
    return (
        select(Setting.key)
        .where(
            Setting.key == "delivery-review:" + NotificationDelivery.id,
            Setting.value["version"].as_integer() == 1,
            NotificationDelivery.state == "review",
            *(Setting.value["binding"][key].as_string() == value for key, value in binding.items()),
        )
        .correlate(NotificationDelivery, Notification)
        .exists()
    )


def _reviewed_clause(prefix, identifier, binding, *correlated):
    """The owner's «Решено» holds only while the record stays exactly as it was reviewed."""
    return (
        select(Setting.key)
        .where(
            Setting.key == prefix + identifier,
            Setting.value["version"].as_integer() == 1,
            *(Setting.value["binding"][key].as_string() == value for key, value in binding.items()),
        )
        .correlate(*correlated)
        .exists()
    )


# A record that should have left its state within this time is stuck.
STALLED_AFTER = timedelta(minutes=15)
SIGNAL_JOB_KINDS = (
    "provision",
    "credential_rotate",
    "cancel_agreement",
    "notification",
    "daily_backup",
    "panel_contact",
)


def signal_cutoff():
    return now() - STALLED_AFTER


# When a record is in the queue. The snapshot and the «Решено» check share these clauses, so a
# record outside the queue can never be marked.
def job_signal_clause(cutoff):
    return and_(
        Job.kind.in_(SIGNAL_JOB_KINDS),
        or_(
            Job.state.in_(["review", "blocked", "failed"]),
            (Job.state == "pending") & (Job.available_at <= cutoff),
        ),
    )


def order_signal_clause(cutoff):
    """Needs `Subscription` outer-joined on the order's subscription."""
    return or_(
        Order.status == "reconciliation_required",
        (Order.status == "paid")
        & Subscription.status.in_(["provisioning_pending", "paid_pending_provisioning"])
        & ~select(Job.id).where(Job.key == "provision:" + Order.id, Job.state == "done").exists()
        & (func.coalesce(Order.fulfilled_at, Order.created_at) <= cutoff),
    )


def inbox_signal_clause(cutoff):
    return or_(Inbox.state == "review", (Inbox.state == "pending") & (Inbox.available_at <= cutoff))


# The three kinds below had no «Решено» upstream. Their markers follow the ones above: a binding
# of everything that makes the record a signal, so any change brings the record back.


def job_review_binding(job):
    return {
        "job_id": job.id,
        "kind": job.kind,
        "state": job.state,
        "attempts": str(job.attempts),
        "last_error": job.last_error or "",
        "available_at": _review_timestamp(job.available_at),
    }


def job_review_token(job):
    return hashlib.sha256(json.dumps(job_review_binding(job), sort_keys=True).encode()).hexdigest()


def job_reviewed_clause():
    binding = {
        "job_id": Job.id,
        "kind": Job.kind,
        "state": Job.state,
        "attempts": cast(Job.attempts, String),
        "last_error": func.coalesce(Job.last_error, ""),
        "available_at": _sql_review_timestamp(Job.available_at),
    }
    return _reviewed_clause("job-review:", Job.id, binding, Job)


def order_review_binding(order):
    return {
        "order_id": order.id,
        "account_id": str(order.account_id),
        "status": order.status,
        "subscription_id": order.subscription_id or "",
        "fulfilled_at": _review_timestamp(order.fulfilled_at),
    }


def order_review_token(order):
    return hashlib.sha256(json.dumps(order_review_binding(order), sort_keys=True).encode()).hexdigest()


def order_reviewed_clause():
    binding = {
        "order_id": Order.id,
        "account_id": cast(Order.account_id, String),
        "status": Order.status,
        "subscription_id": func.coalesce(Order.subscription_id, ""),
        "fulfilled_at": _sql_review_timestamp(Order.fulfilled_at),
    }
    return _reviewed_clause("order-review:", Order.id, binding, Order)


def inbox_review_binding(event):
    return {
        "event_id": event.id,
        "event_key": event.event_key,
        "state": event.state,
        "attempts": str(event.attempts),
        "last_error": event.last_error or "",
        "available_at": _review_timestamp(event.available_at),
    }


def inbox_review_token(event):
    return hashlib.sha256(json.dumps(inbox_review_binding(event), sort_keys=True).encode()).hexdigest()


def inbox_reviewed_clause():
    binding = {
        "event_id": Inbox.id,
        "event_key": Inbox.event_key,
        "state": Inbox.state,
        "attempts": cast(Inbox.attempts, String),
        "last_error": func.coalesce(Inbox.last_error, ""),
        "available_at": _sql_review_timestamp(Inbox.available_at),
    }
    return _reviewed_clause("inbox-review:", Inbox.id, binding, Inbox)


ALERT_RECORDS_SHOWN = 10
ALERT_CATEGORIES = KIND_LABELS
ALERT_STATES = STATE_LABELS
alert_age = age_label


def operations_link(settings, since):
    """The queue page filtered to the new records; none without a public HTTPS address."""
    base = safe_url(getattr(settings, "webhook_base_url", None))
    return base.rstrip("/") + "/operations?since=" + since_param(since) if base else None


def alert_record_lines(snapshot):
    """Newest records, one per line, under the link to the queue page."""
    shown = snapshot["items"][:ALERT_RECORDS_SHOWN]
    lines = [
        f"{ALERT_CATEGORIES[item['kind']]} {item['reference'][:6]} · "
        f"{ALERT_STATES.get(item['state'], item['state'])} · {alert_age(item['age_seconds'])}"
        for item in shown
    ]
    if snapshot["signal_count"] > len(shown):
        lines.append(f"И ещё {snapshot['signal_count'] - len(shown)}.")
    return lines


def operational_alert_body(snapshot, *, local_test=False, link=None):
    counts = snapshot["counts"]
    prefix = "Тестовый стенд.\n\n" if local_test is True else ""
    return (
        prefix
        + f"Записей, требующих внимания: {snapshot['signal_count']}.\n"
        + f"Фоновые задачи: {counts['job']}\n"
        + f"Заказы: {counts['order']}\n"
        + f"Платёжные события: {counts['payment_event']}\n"
        + f"Операции провайдера: {counts['provider_operation']}\n"
        + f"Доставка уведомлений: {counts['delivery']}\n"
        + f"Оплаты в боте: {counts['checkout']}\n\n"
        + "Счётчики показывают количество записей. Один заказ может учитываться в нескольких категориях.\n\n"
        + (f"Новые записи в очереди: {link}\n\n" if link else "")
        + "Последние записи:\n"
        + "\n".join(alert_record_lines(snapshot))
        + "\n\nПовтор выдачи доступа не выполняет повторное списание денег."
    )


AUTO_DELIVERY_REVIEW_AFTER = timedelta(hours=24)
AUTO_DELIVERY_REVIEW_BATCH = 200
# Review deliveries older than this were auto-acknowledged already; they stay in state review,
# so without this bound every pass would recheck all of them.
DELIVERY_REVIEW_SCAN = AUTO_DELIVERY_REVIEW_AFTER + timedelta(hours=1)
# Written on the first owner alert pass. Records that were already older than the auto-resolve
# window then are history from before the signal existed: they stay in the admin queue but
# never produce an owner alert.
ALERT_BASELINE_KEY = "operational-alert-baseline"
# Shop checkouts in these states should leave them within minutes; longer means stuck.
CHECKOUT_STALLED_STATES = ("creating", "unknown", "paid", "provisioning")


def checkout_review_binding(checkout):
    return {
        "checkout_id": checkout.id,
        "state": checkout.state,
        "review": "1" if checkout.review else "0",
        "provider": checkout.provider,
        "provider_status": checkout.provider_status or "",
        "external_id": checkout.external_id or "",
        "last_error": checkout.last_error or "",
        "attempts": str(checkout.attempts),
        "amount_minor": str(checkout.amount_minor),
        "currency": checkout.currency,
    }


def checkout_review_token(checkout):
    return hashlib.sha256(json.dumps(checkout_review_binding(checkout), sort_keys=True).encode()).hexdigest()


def checkout_acknowledgeable_clause():
    """Only a checkout held for manual review can be closed by the owner, never a stuck payment."""
    return or_(Checkout.review.is_(True), Checkout.state == "manual_review")


def checkout_reviewed_clause():
    """The owner's «Решено» holds only while the checkout stays exactly as it was reviewed."""
    binding = {
        "checkout_id": Checkout.id,
        "state": Checkout.state,
        "review": case((Checkout.review.is_(True), "1"), else_="0"),
        "provider": Checkout.provider,
        "provider_status": func.coalesce(Checkout.provider_status, ""),
        "external_id": func.coalesce(Checkout.external_id, ""),
        "last_error": func.coalesce(Checkout.last_error, ""),
        "attempts": cast(Checkout.attempts, String),
        "amount_minor": cast(Checkout.amount_minor, String),
        "currency": Checkout.currency,
    }
    return (
        select(Setting.key)
        .where(
            Setting.key == "checkout-review:" + Checkout.id,
            Setting.value["version"].as_integer() == 1,
            checkout_acknowledgeable_clause(),
            *(Setting.value["binding"][key].as_string() == value for key, value in binding.items()),
        )
        .correlate(Checkout)
        .exists()
    )


def checkout_since():
    """When a checkout last moved: its newest provider event, else its creation."""
    return func.coalesce(
        select(func.max(CheckoutEvent.received_at))
        .where(CheckoutEvent.checkout_id == Checkout.id)
        .correlate(Checkout)
        .scalar_subquery(),
        Checkout.created_at,
    )


ENTITIES = {
    "job": Job,
    "order": Order,
    "payment_event": Inbox,
    "provider_operation": ProviderOperation,
    "delivery": NotificationDelivery,
    "checkout": Checkout,
}
# The per-kind order of the snapshot; the shown list is then sorted by `since_column_of`.
ORDERING = {
    "job": Job.available_at,
    "order": Order.created_at,
    "payment_event": Inbox.created_at,
    "provider_operation": Order.created_at,
    "delivery": NotificationDelivery.available_at,
    "checkout": Checkout.created_at,
}


def since_column_of(kind):
    """When the record appeared in the queue."""
    return {
        "job": Job.available_at,
        "order": func.coalesce(Order.fulfilled_at, Order.created_at),
        "payment_event": Inbox.created_at,
        "provider_operation": Order.created_at,
        "delivery": NotificationDelivery.available_at,
        "checkout": checkout_since(),
    }[kind]


class OperationalMonitor:
    def __init__(self, db, settings):
        self.db, self.settings = db, settings

    def auto_acknowledge_deliveries(self, older_than=AUTO_DELIVERY_REVIEW_AFTER):
        """Close stale delivery review signals exactly like the owner's «Решено» button.

        The delivery row is not changed and nothing is resent: an unknown or rejected
        Telegram/email delivery can never be retried safely. A marker plus an Audit row
        record that the system acknowledged the signal.
        """
        from .db import Audit

        moment = now()
        acknowledged = 0
        with self.db.transaction() as session:
            session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('operational-alert',0))"))
            rows = session.execute(
                select(NotificationDelivery, Notification)
                .join(Notification, Notification.id == NotificationDelivery.notification_id)
                .where(
                    NotificationDelivery.state == "review",
                    NotificationDelivery.available_at <= moment - older_than,
                    NotificationDelivery.available_at > moment - max(older_than, DELIVERY_REVIEW_SCAN),
                    ~delivery_reviewed_clause(),
                )
                .order_by(NotificationDelivery.available_at, NotificationDelivery.id)
                .limit(AUTO_DELIVERY_REVIEW_BATCH)
                .with_for_update(of=NotificationDelivery, skip_locked=True)
            ).all()
            for delivery, notification in rows:
                binding = delivery_review_binding(delivery, notification)
                value = {
                    "version": 1,
                    "binding": binding,
                    "actor_id": "system",
                    "reviewed_at": moment.isoformat(),
                    "automatic": True,
                }
                marker = session.get(Setting, "delivery-review:" + delivery.id, with_for_update=True)
                previous = marker.value if marker else None
                if marker:
                    marker.value = value
                else:
                    session.add(Setting(key="delivery-review:" + delivery.id, value=value))
                session.add(
                    Audit(
                        actor_id=None,
                        action="notification_delivery_reviewed",
                        target=delivery.id,
                        reason="Автоматически: доставка не подтверждена более суток, повторная отправка не выполняется.",
                        details={"before": previous, "after": value},
                    )
                )
                acknowledged += 1
        return acknowledged

    def snapshot(self, limit=50):
        with self.db.transaction() as session:
            return self.snapshot_in(session, limit)

    def _queries(self, moment):
        cutoff = moment - STALLED_AFTER
        return {
            "job": select(Job).where(job_signal_clause(cutoff), ~job_reviewed_clause()),
            "order": (
                select(Order)
                .outerjoin(Subscription, Subscription.id == Order.subscription_id)
                .where(order_signal_clause(cutoff), ~order_reviewed_clause())
            ),
            "payment_event": select(Inbox).where(inbox_signal_clause(cutoff), ~inbox_reviewed_clause()),
            "provider_operation": (
                select(ProviderOperation, Order)
                .join(Order, Order.id == ProviderOperation.order_id)
                .where(
                    ProviderOperation.state.in_(["outcome_unknown", "review"]),
                    ~provider_reviewed_clause(),
                )
            ),
            "delivery": (
                select(NotificationDelivery, Notification)
                .join(Notification, Notification.id == NotificationDelivery.notification_id)
                .where(
                    or_(
                        (NotificationDelivery.state == "review")
                        & (NotificationDelivery.available_at > moment - DELIVERY_REVIEW_SCAN)
                        & ~delivery_reviewed_clause(),
                        (NotificationDelivery.state == "pending")
                        & (NotificationDelivery.available_at <= cutoff),
                    ),
                    # An undelivered alert must not become the next alert's reason.
                    Notification.kind != "operational_alert",
                )
            ),
            "checkout": select(Checkout, checkout_since()).where(
                or_(
                    checkout_acknowledgeable_clause() & ~checkout_reviewed_clause(),
                    Checkout.state.in_(CHECKOUT_STALLED_STATES) & (checkout_since() <= cutoff),
                )
            ),
        }

    def keys_in(
        self,
        session,
        limit=50,
        *,
        not_before=None,
        with_labels=False,
        newest_first=False,
        kinds=None,
        states=None,
        reference=None,
    ):
        """Exact counts and the first `limit` open records as (kind, id, since), nothing more.

        Only ids and times are read here: the per-record lookups of `rows_in` run for the records
        that are shown. `states` and `reference` narrow the counts and the keys; `kinds` narrows
        only the keys, so the counts still show every kind.
        """
        limit = max(1, min(int(limit), 200))
        moment = now()
        counts, keys, labels, label_since = {}, [], [], {}
        for kind, query in self._queries(moment).items():
            entity = ENTITIES[kind]
            state_column = Order.status if kind == "order" else entity.state
            since_column = since_column_of(kind)
            if not_before is not None:
                query = query.where(since_column >= not_before)
            if states is not None:
                query = query.where(state_column.in_(list(states)))
            if reference is not None:
                query = query.where(entity.id == reference)
            counts[kind] = session.scalar(select(func.count()).select_from(query.subquery()))
            if with_labels:
                # Every record, not only the displayed ones: a new record must never hide behind
                # the display limit.
                columns = (entity.id, state_column, since_column)
                for identifier, state, since in session.execute(query.with_only_columns(*columns)):
                    labels.append(f"{kind}:{identifier}:{state}")
                    # When the record appeared: the queue link starts from the oldest new one.
                    label_since[labels[-1]] = since.replace(tzinfo=since.tzinfo or UTC)
            if kinds is not None and kind not in kinds:
                continue
            ordering = ORDERING[kind].desc() if newest_first else ORDERING[kind]
            listed = query.with_only_columns(entity.id, since_column).order_by(ordering).limit(limit)
            for identifier, since in session.execute(listed):
                since = since.replace(tzinfo=since.tzinfo or UTC)
                age = max(0, int((moment - since).total_seconds()))
                keys.append(
                    (age * (1 if newest_first else -1), kind + ":" + identifier, kind, identifier, since)
                )
        keys.sort(key=lambda key: key[:2])
        result = {
            "keys": [(kind, identifier, since) for *_, kind, identifier, since in keys[:limit]],
            "counts": counts,
            "moment": moment,
        }
        if with_labels:
            result["labels"] = sorted(labels)
            result["label_since"] = label_since
        return result

    def rows_in(self, session, keys, moment):
        """The full rows for `keys` (kind, id, ...), in the same order; a record that left the
        queue meanwhile is skipped."""
        wanted = {}
        for kind, identifier, *_ in keys:
            wanted.setdefault(kind, []).append(identifier)
        found = {}
        queries = self._queries(moment)
        for kind, identifiers in wanted.items():
            query = queries[kind].where(ENTITIES[kind].id.in_(identifiers))
            for record in session.execute(query):
                item = record[0]
                state = item.status if kind == "order" else item.state
                since = (
                    (item.fulfilled_at or item.created_at)
                    if kind == "order"
                    else (
                        record[1].created_at
                        if kind == "provider_operation"
                        # A computed column; stored times are UTC.
                        else record[1].replace(tzinfo=record[1].tzinfo or UTC)
                        if kind == "checkout"
                        else item.created_at
                        if kind == "payment_event"
                        else item.available_at
                    )
                )
                order_id = (
                    item.id
                    if kind in {"order", "checkout"}
                    else item.order_id
                    if kind == "provider_operation"
                    else (item.payload.get("order_id") if kind == "job" else None)
                )
                if (
                    kind == "payment_event"
                    and item.payload.get("source") == "settlement_refresh"
                    and all(
                        isinstance(item.payload.get(key), str) and 1 <= len(item.payload[key]) <= 64
                        for key in ("payment_id", "order_id")
                    )
                ):
                    payment = session.get(Payment, item.payload.get("payment_id", ""))
                    candidate = session.get(Order, item.payload.get("order_id", ""))
                    operation = (
                        session.scalar(
                            select(ProviderOperation).where(ProviderOperation.order_id == candidate.id)
                        )
                        if candidate
                        else None
                    )
                    if (
                        payment
                        and candidate
                        and operation
                        and payment.provider in PROVIDERS
                        and payment.provider == operation.request.get("provider")
                        and payment.order_id == candidate.id
                        and payment.account_id == candidate.account_id
                        and payment.environment == candidate.environment == "sandbox"
                        and payment.amount == candidate.amount
                        and payment.currency == candidate.currency
                        and payment.provider_id == operation.provider_id
                        and payment.terminal == operation.terminal
                    ):
                        order_id = candidate.id
                if (
                    kind == "job"
                    and item.kind == "provision"
                    and not order_id
                    and item.key.startswith("provision:")
                ):
                    candidate = session.get(Order, item.key[len("provision:") :])
                    if (
                        candidate
                        and candidate.account_id == item.account_id
                        and candidate.subscription_id == item.payload.get("subscription_id")
                    ):
                        order_id = candidate.id
                retry_kind = (
                    "provisioning" if kind == "job" and item.kind == "provision" and order_id else None
                )
                can_acknowledge = (
                    kind in {"job", "order", "payment_event"}
                    or (kind == "delivery" and item.state == "review")
                    or (kind == "checkout" and (item.review or item.state == "manual_review"))
                    or (
                        kind == "provider_operation"
                        and bool(
                            session.scalar(
                                select(ProviderOperation.id)
                                .join(Order, Order.id == ProviderOperation.order_id)
                                .where(ProviderOperation.id == item.id, provider_acknowledgeable_clause())
                            )
                        )
                    )
                )
                found[(kind, item.id)] = {
                    "key": kind + ":" + item.id,
                    "kind": kind,
                    "reference": item.id,
                    "order_id": order_id,
                    "state": state,
                    "age_seconds": max(0, int((moment - since).total_seconds())),
                    "since": since.isoformat(),
                    "reason": (
                        "Результат создания счёта неизвестен. Автоматическая сверка продолжается; повторный счёт не создаётся."
                        if kind == "provider_operation" and can_acknowledge
                        else "Неизвестен результат платежа: требуется сверка, новое списание запрещено."
                        if kind == "provider_operation"
                        else "Оплата требует ручной сверки."
                        if kind == "checkout" and (item.review or state == "manual_review")
                        else "Оплата получена, выдача доступа задерживается."
                        if kind == "checkout" and state in {"paid", "provisioning"}
                        else "Результат создания счёта неизвестен, требуется сверка."
                        if kind == "checkout"
                        else "Платёжное событие ожидает обработки или проверки."
                        if kind == "payment_event"
                        else "Уведомление ожидает доставки или проверки неизвестного результата."
                        if kind == "delivery"
                        else "Заказ требует сверки оплаты и оплаченных прав."
                        if kind == "order" and state == "reconciliation_required"
                        else "Оплата получена, выдача доступа задерживается."
                        if kind == "order"
                        else "Выдача доступа ожидает восстановления."
                        if item.kind == "provision"
                        else "Задача ожидает восстановления или ручной проверки."
                    ),
                    "retry_kind": retry_kind,
                    "can_acknowledge": can_acknowledge,
                    "ack_token": (
                        delivery_review_token(item, record[1])
                        if kind == "delivery"
                        else checkout_review_token(item)
                        if kind == "checkout"
                        else job_review_token(item)
                        if kind == "job"
                        else order_review_token(item)
                        if kind == "order"
                        else inbox_review_token(item)
                        if kind == "payment_event"
                        else provider_review_token(item, record[1])
                    )
                    if can_acknowledge
                    else None,
                }
        return [found[(kind, identifier)] for kind, identifier, *_ in keys if (kind, identifier) in found]

    def snapshot_in(
        self,
        session,
        limit=50,
        *,
        not_before=None,
        with_labels=False,
        newest_first=False,
        kinds=None,
        states=None,
        reference=None,
    ):
        """Open records, newest or oldest first; see `keys_in` for the filters."""
        listed = self.keys_in(
            session,
            limit,
            not_before=not_before,
            with_labels=with_labels,
            newest_first=newest_first,
            kinds=kinds,
            states=states,
            reference=reference,
        )
        counts, moment = listed["counts"], listed["moment"]
        result = {
            "items": self.rows_in(session, listed["keys"], moment),
            "signal_count": sum(counts.values()),
            "counts": counts,
            "truncated": sum(counts.values()) > max(1, min(int(limit), 200)),
            "stalled_after_seconds": 900,
            "checked_at": moment.isoformat(),
        }
        if with_labels:
            result["labels"] = listed["labels"]
            result["label_since"] = listed["label_since"]
        return result

    def notify_owner(self):
        with self.db.transaction() as session:
            session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended('operational-alert',0))"))
            moment = now()
            baseline = session.get(Setting, ALERT_BASELINE_KEY)
            if baseline is None:
                baseline = Setting(key=ALERT_BASELINE_KEY, value={"started_at": moment.isoformat()})
                session.add(baseline)
            started = datetime.fromisoformat(baseline.value["started_at"])
            snapshot = self.snapshot_in(
                session,
                ALERT_RECORDS_SHOWN,
                not_before=started - AUTO_DELIVERY_REVIEW_AFTER,
                with_labels=True,
                newest_first=True,
            )
            # Records the standalone ports store themselves (manual reviews, failed jobs and
            # messages) count and alert like the monitor's own.
            from shop_bot.standalone.jobs import add_to_alert

            snapshot = add_to_alert(
                session,
                snapshot,
                started - AUTO_DELIVERY_REVIEW_AFTER,
                moment,
                ALERT_RECORDS_SHOWN,
            )
            labels, label_since = snapshot["labels"], snapshot["label_since"]
            permissions = StaffPermissions(SimpleNamespace(db=self.db, settings=self.settings))
            candidates = session.scalars(
                select(Account).where(
                    Account.telegram_id.in_(telegram_admin_ids(self.settings)),
                )
            )
            # The same unresolved records are announced once; only a new record (or a changed
            # state) produces another message, never an hourly repeat of an unchanged queue.
            signature = hashlib.sha256(json.dumps(labels).encode()).hexdigest()
            emitted = 0
            for owner in candidates:
                if permissions.role_in(session, owner) != "owner":
                    continue
                marker_key = "operational-alert:" + str(owner.id)
                marker = session.get(Setting, marker_key)
                seen = []
                if marker:
                    previous = datetime.fromisoformat(marker.value["notified_at"])
                    seen = marker.value.get("labels")
                    seen = seen if isinstance(seen, list) else []
                    if set(labels) <= set(seen):
                        # Forget resolved records, so one that comes back counts as new.
                        if seen != labels:
                            marker.value = {**marker.value, "labels": labels}
                        continue
                    if moment - previous < timedelta(hours=1):
                        continue
                if not labels:
                    continue
                seen = set(seen)
                fresh = [label_since[label] for label in labels if label not in seen]
                link = operations_link(self.settings, min(fresh, default=moment))
                bucket = int(moment.timestamp() // 3600)
                NotificationService(self.db, self.settings).emit_in(
                    session,
                    owner.id,
                    f"operational-alert:{bucket}:{signature[:24]}",
                    "operational_alert",
                    "Операции требуют внимания",
                    operational_alert_body(
                        snapshot, local_test=getattr(self.settings, "local_test", False), link=link
                    ),
                    owner_only=True,
                )
                value = {"signature": signature, "labels": labels, "notified_at": moment.isoformat()}
                if marker:
                    marker.value = value
                else:
                    session.add(Setting(key=marker_key, value=value))
                emitted += 1
            return emitted
