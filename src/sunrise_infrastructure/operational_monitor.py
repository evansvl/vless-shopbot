"""Очередь проблемных операций и ограниченные по частоте предупреждения владельцу."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from shop_bot.integrations.payments import PROVIDERS
from shop_bot.port.models import Checkout, CheckoutEvent
from sqlalchemy import BigInteger, String, and_, case, cast, func, or_, select, text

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
    def timestamp(column):
        return func.coalesce(cast(cast(func.extract("epoch", column) * 1000000, BigInteger), String), "")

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


ALERT_RECORDS_SHOWN = 10
ALERT_CATEGORIES = {
    "job": "Фоновая задача",
    "order": "Заказ",
    "payment_event": "Платёжное событие",
    "provider_operation": "Операция провайдера",
    "delivery": "Доставка уведомления",
    "checkout": "Оплата в боте",
}
ALERT_STATES = {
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


def alert_age(seconds):
    if seconds < 3600:
        return f"{seconds // 60} мин"
    if seconds < 48 * 3600:
        return f"{seconds // 3600} ч"
    return f"{seconds // 86400} дн."


def alert_record_lines(snapshot):
    """Newest records, one per line: our build has no operations queue page to link to."""
    shown = snapshot["items"][:ALERT_RECORDS_SHOWN]
    lines = [
        f"{ALERT_CATEGORIES[item['kind']]} {item['reference'][:6]} · "
        f"{ALERT_STATES.get(item['state'], item['state'])} · {alert_age(item['age_seconds'])}"
        for item in shown
    ]
    if snapshot["signal_count"] > len(shown):
        lines.append(f"И ещё {snapshot['signal_count'] - len(shown)}.")
    return lines


def operational_alert_body(snapshot, *, local_test=False):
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

    def snapshot_in(self, session, limit=50, *, not_before=None, with_labels=False, newest_first=False):
        limit = max(1, min(int(limit), 200))
        moment, cutoff = now(), now() - timedelta(minutes=15)
        rows, counts, labels = [], {}, []
        job_query = select(Job).where(
            Job.kind.in_(
                [
                    "provision",
                    "credential_rotate",
                    "cancel_agreement",
                    "notification",
                    "daily_backup",
                    "panel_contact",
                ]
            ),
            or_(
                Job.state.in_(["review", "blocked", "failed"]),
                (Job.state == "pending") & (Job.available_at <= cutoff),
            ),
        )
        order_query = (
            select(Order)
            .outerjoin(Subscription, Subscription.id == Order.subscription_id)
            .where(
                or_(
                    Order.status == "reconciliation_required",
                    (Order.status == "paid")
                    & Subscription.status.in_(["provisioning_pending", "paid_pending_provisioning"])
                    & ~select(Job.id).where(Job.key == "provision:" + Order.id, Job.state == "done").exists()
                    & (func.coalesce(Order.fulfilled_at, Order.created_at) <= cutoff),
                )
            )
        )
        inbox_query = select(Inbox).where(
            or_(Inbox.state == "review", (Inbox.state == "pending") & (Inbox.available_at <= cutoff))
        )
        provider_query = (
            select(ProviderOperation, Order)
            .join(Order, Order.id == ProviderOperation.order_id)
            .where(
                ProviderOperation.state.in_(["outcome_unknown", "review"]),
                ~provider_reviewed_clause(),
            )
        )
        delivery_query = (
            select(NotificationDelivery, Notification)
            .join(Notification, Notification.id == NotificationDelivery.notification_id)
            .where(
                or_(
                    (NotificationDelivery.state == "review")
                    & (NotificationDelivery.available_at > moment - DELIVERY_REVIEW_SCAN)
                    & ~delivery_reviewed_clause(),
                    (NotificationDelivery.state == "pending") & (NotificationDelivery.available_at <= cutoff),
                ),
                # An undelivered alert must not become the next alert's reason.
                Notification.kind != "operational_alert",
            )
        )
        checkout_query = select(Checkout, checkout_since()).where(
            or_(
                checkout_acknowledgeable_clause() & ~checkout_reviewed_clause(),
                Checkout.state.in_(CHECKOUT_STALLED_STATES) & (checkout_since() <= cutoff),
            )
        )
        since_columns = {
            "job": Job.available_at,
            "order": func.coalesce(Order.fulfilled_at, Order.created_at),
            "payment_event": Inbox.created_at,
            "provider_operation": Order.created_at,
            "delivery": NotificationDelivery.available_at,
            "checkout": checkout_since(),
        }
        for kind, query in [
            ("job", job_query),
            ("order", order_query),
            ("payment_event", inbox_query),
            ("provider_operation", provider_query),
            ("delivery", delivery_query),
            ("checkout", checkout_query),
        ]:
            if not_before is not None:
                query = query.where(since_columns[kind] >= not_before)
            counts[kind] = session.scalar(select(func.count()).select_from(query.subquery()))
            if with_labels:
                # Every record, not only the displayed ones: a new record must never hide behind
                # the display limit.
                entity = {
                    "job": Job,
                    "order": Order,
                    "payment_event": Inbox,
                    "provider_operation": ProviderOperation,
                    "delivery": NotificationDelivery,
                    "checkout": Checkout,
                }[kind]
                columns = (entity.id, Order.status if kind == "order" else entity.state)
                labels.extend(
                    f"{kind}:{identifier}:{state}"
                    for identifier, state in session.execute(query.with_only_columns(*columns))
                )
            ordering = {
                "job": Job.available_at,
                "order": Order.created_at,
                "payment_event": Inbox.created_at,
                "provider_operation": Order.created_at,
                "delivery": NotificationDelivery.available_at,
                "checkout": Checkout.created_at,
            }[kind]
            ordering = ordering.desc() if newest_first else ordering
            for record in session.execute(query.order_by(ordering).limit(limit)):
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
                    (kind == "delivery" and item.state == "review")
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
                rows.append(
                    {
                        "key": kind + ":" + item.id,
                        "kind": kind,
                        "reference": item.id,
                        "order_id": order_id,
                        "state": state,
                        "age_seconds": max(0, int((moment - since).total_seconds())),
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
                            else provider_review_token(item, record[1])
                        )
                        if can_acknowledge
                        else None,
                    }
                )
        rows.sort(key=lambda item: (item["age_seconds"] * (1 if newest_first else -1), item["key"]))
        result = {
            "items": rows[:limit],
            "signal_count": sum(counts.values()),
            "counts": counts,
            "truncated": sum(counts.values()) > limit,
            "stalled_after_seconds": 900,
            "checked_at": moment.isoformat(),
        }
        if with_labels:
            result["labels"] = sorted(labels)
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
            labels = snapshot["labels"]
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
                bucket = int(moment.timestamp() // 3600)
                NotificationService(self.db, self.settings).emit_in(
                    session,
                    owner.id,
                    f"operational-alert:{bucket}:{signature[:24]}",
                    "operational_alert",
                    "Операции требуют внимания",
                    operational_alert_body(snapshot, local_test=getattr(self.settings, "local_test", False)),
                    owner_only=True,
                )
                value = {"signature": signature, "labels": labels, "notified_at": moment.isoformat()}
                if marker:
                    marker.value = value
                else:
                    session.add(Setting(key=marker_key, value=value))
                emitted += 1
            return emitted
