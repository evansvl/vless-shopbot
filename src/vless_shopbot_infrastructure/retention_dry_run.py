"""Read-only preview: who panel deletion after expiry would remove.

Inside the app container:

    docker compose exec bot python -m vless_shopbot_infrastructure.retention_dry_run [--days N] [--csv]

One read-only transaction: no writes, no row locks, no panel or HTTP calls. The real retention
decision (scope proof, fences, financial holds, expiry horizon) runs as if deletion were turned
on with N days. Before a real deletion the bot also checks the expiry in the panel itself.
Rows come in three groups: deleted once turned on, deleted later when a temporary hold clears
by itself, and kept until the reason is resolved.
"""

import argparse
import csv
import logging
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

from sqlalchemy import event, or_, select, text
from vless_shopbot_core.errors import DomainError
from vless_shopbot_core.plural import day_count

from .db import Account, Database, Setting, Subscription, now
from .panel_v3 import instant
from .retention import RetentionPolicy, RetentionService, policy_in, state_in
from .subscription_archive import unarchived_subscription_clause

NOW = "Удалится при включении"
LATER = "Удалится позже, когда снимется задержка"
NEVER = "Не удалится, пока причина не устранена"
# Each _holds/decision_in reason, its group and plain text. LATER: the hold clears by itself
# (an order expires or is paid, a background job or reconciliation finishes, a fresh panel
# observation arrives) and the next pass deletes the subscription without asking. NEVER: the
# subscription stays until a person acts (refund or legacy review, import authorization) or the
# reason itself ends (paid future period, active auto-renewal, panel restriction, dispute).
HOLDS = {
    "payment_unresolved": (LATER, "есть незавершённый заказ"),
    "payment_unfulfilled": (LATER, "оплаченный заказ ещё не выдан"),
    "provider_unresolved": (LATER, "операция у платёжного провайдера не завершена"),
    "inbox_unresolved": (LATER, "есть необработанные платёжные события"),
    "job_unresolved": (LATER, "есть незавершённые фоновые задачи"),
    "expiry_unverified": (LATER, "срок окончания пока не подтверждён панелью"),
    "paid_rights": (NEVER, "есть оплаченный срок"),
    "agreement_unstopped": (NEVER, "действует автопродление"),
    "restricted": (NEVER, "подписка ограничена или открыт спор"),
    "disputed": (NEVER, "открыт спор"),
    "refund_unresolved": (NEVER, "возврат ждёт решения"),
    "legacy_operation_review": (NEVER, "историческая операция ждёт проверки"),
    "import_requires_review": (NEVER, "импортированный пользователь панели без разрешения на удаление"),
    "scope_unverified": (NEVER, "привязка к панели не подтверждена"),
    "deployment_retention_disabled": (NEVER, "удаление запрещено настройками установки"),
}
COLUMNS = (
    "Аккаунт",
    "Username",
    "Telegram ID",
    "Подписка",
    "Окончание",
    "Дней после окончания",
    "Причина",
)
CSV_COLUMNS = (
    "group",
    "account_id",
    "username",
    "telegram_id",
    "subscription_id",
    "subscription_name",
    "expires_at_msk",
    "days_since_expiry",
    "reason",
)


def pre_update_sql(days=7):
    """Superset for the early release/v3.0.0 schema: bound to the panel, expired N days ago, not archived."""
    if type(days) is not int or not 1 <= days <= 365:
        raise ValueError("days must be 1..365")
    return f"""SELECT a.id AS account_id,
       COALESCE('@' || a.telegram_username, 'нет') AS username,
       a.telegram_id,
       s.id AS subscription_id,
       s.name AS subscription_name,
       to_char(s.expires_at AT TIME ZONE INTERVAL '+03:00', 'DD.MM.YYYY HH24:MI') AS expires_msk,
       date_part('day', now() - s.expires_at)::int AS days_since_expiry,
       count(*) OVER () AS total
FROM v5_subscriptions s
JOIN v5_accounts a ON a.id = s.account_id
WHERE (s.panel_user_id IS NOT NULL OR s.panel_uuid IS NOT NULL)
  AND s.expires_at <= now() - INTERVAL '{days} days'
  AND NOT EXISTS (SELECT 1 FROM v5_settings x WHERE x.key = 'archive:' || s.id)
ORDER BY s.expires_at;"""


@dataclass(frozen=True)
class Row:
    account_id: int
    username: str
    telegram_id: str
    subscription_id: str
    subscription_name: str
    expires_at: datetime
    days_since: int
    group: str
    reason: str = ""


@dataclass(frozen=True)
class Preview:
    days: int
    policy: str
    rows: list

    def group(self, name):
        return [row for row in self.rows if row.group == name]


def policy_state_in(session):
    """The current policy as text and the days the preview uses by default (7 when off)."""
    try:
        policy = policy_in(session)
    except DomainError:
        return "настройки удаления требуют проверки", 7
    if policy.deletes:
        return "включено, через " + day_count(policy.days_after_expiry), policy.days_after_expiry
    return "удаление выключено", 7


def _plain(value):
    return " ".join(str(value).split())


def _fenced_in(session, sub):
    """A deletion already in progress goes ahead once deletion is on; a reviewed one does not."""
    try:
        state = state_in(session, sub)
    except DomainError:
        return NEVER, "состояние удаления требует проверки", None
    if state is not None and state.phase in {"pending", "in_flight", "unknown"}:
        return NOW, "удаление уже запланировано", instant(state.expires_at)
    if state is not None and state.phase == "review":
        return NEVER, "удаление на ручной проверке", instant(state.expires_at)
    return NEVER, "удаление требует проверки", None


def preview_in(session, service, moment, days=None):
    label, current = policy_state_in(session)
    days = days or current
    policy = RetentionPolicy(enabled=True, days_after_expiry=days)
    found = []
    rows = session.execute(
        select(Subscription, Account)
        .join(Account, Account.id == Subscription.account_id)
        .where(
            Subscription.expires_at <= moment - policy.delay,
            or_(Subscription.panel_user_id.is_not(None), Subscription.panel_uuid.is_not(None)),
            unarchived_subscription_clause(),
        )
        .order_by(Subscription.id)
    ).all()
    for sub, account in rows:
        decision = service.queue_decision_in(session, sub, moment, policy)
        if decision.reason == "not_due":
            continue
        expiry = decision.effective_expiry
        if decision.eligible:
            group, reason = NOW, ""
        elif decision.reason == "fenced":
            group, reason, expiry = _fenced_in(session, sub)
        else:
            # An unknown reason is reported as temporary: the owner is warned rather than reassured.
            group, reason = HOLDS.get(decision.reason, (LATER, decision.reason))
        expiry = expiry or sub.expires_at
        found.append(
            Row(
                account_id=account.id,
                username="@" + account.telegram_username if account.telegram_username else "нет",
                telegram_id=str(account.telegram_id) if account.telegram_id is not None else "нет",
                subscription_id=sub.id,
                subscription_name=_plain(sub.name),
                expires_at=expiry,
                days_since=(moment - expiry).days,
                group=group,
                reason=reason,
            )
        )
    return Preview(days, label, found)


class _ReadOnlyPolicy:
    """The production scope without its runtime: the instance id from the database."""

    production = True

    def __init__(self, scope_id):
        self.scope = SimpleNamespace(scope_id=scope_id)

    def require_current(self, session, capability=None):
        return None


class _ReadOnlyPanel:
    """Scope proof only: no HTTP client, the binding registration is not kept."""

    contract = "3.4_id"

    def __init__(self, policy, api_host):
        self.runtime_policy, self.api_host = policy, api_host

    def register_project_binding(self, binding, **_):
        return None


def _panel_host_in(session):
    from shop_bot.core.config import get_settings

    url = get_settings().remnawave_base_url
    if not url:
        row = session.get(Setting, "site:remnawave_base_url")
        url = row.value.get("value") if row and isinstance(row.value, dict) else ""
    return urlsplit((url or "").rstrip("/")).hostname


def production_service(db, session):
    marker = session.get(Setting, "application_instance")
    scope_id = marker.value.get("id") if marker and isinstance(marker.value, dict) else None
    if not scope_id:
        raise SystemExit("Бот ещё не настроен: в базе нет экземпляра приложения.")
    policy = _ReadOnlyPolicy(scope_id)
    commerce = SimpleNamespace(
        db=db,
        panel_provider=_ReadOnlyPanel(policy, _panel_host_in(session)),
        runtime_policy=policy,
        local_test=False,
        live=True,
    )
    return RetentionService(commerce, SimpleNamespace())


def _refuse_writes(session, *_):
    if session.new or session.dirty or session.deleted:
        raise RuntimeError("retention_dry_run_write_refused")


@contextmanager
def read_only(db):
    """One transaction that is rolled back; PostgreSQL also refuses any write in it."""
    with db.sessions() as session:
        event.listen(session, "before_flush", _refuse_writes)
        if session.get_bind().dialect.name == "postgresql":
            session.execute(text("SET TRANSACTION READ ONLY"))
        try:
            yield session
        finally:
            session.rollback()


def _table(rows, columns):
    widths = [max(len(column), *(len(row[i]) for row in rows)) for i, column in enumerate(columns)]
    return [
        "  ".join(value.ljust(width) for value, width in zip(line, widths, strict=True)).rstrip()
        for line in [columns, *rows]
    ]


MOSCOW = timezone(timedelta(hours=3), "MSK")


def _moscow(value):
    """«31.12.2026 21:30 МСК»; «Уточняется» for no date or one without a time zone.

    The old bot's `moscow_datetime` (dates.py), kept here when the bot is removed.
    """
    if not value:
        return "Уточняется"
    try:
        parsed = (
            value
            if isinstance(value, datetime)
            else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        )
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return "Уточняется"
        return parsed.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M МСК")
    except (ValueError, TypeError, OverflowError):
        return "Уточняется"


def _cells(row):
    return (
        str(row.account_id),
        row.username,
        row.telegram_id,
        f"{row.subscription_name} ({row.subscription_id})",
        _moscow(row.expires_at),
        str(row.days_since),
        row.reason,
    )


def render(preview):
    lines = [f"Проверка без изменений: удаление через {day_count(preview.days)} после окончания срока."]
    for name in (NOW, LATER, NEVER):
        rows = preview.group(name)
        lines += ["", name + ":"]
        lines += _table([_cells(row) for row in rows], COLUMNS) if rows else ["нет"]
    lines += [
        "",
        f"Удалится при включении: {len(preview.group(NOW))}",
        f"Удалится позже: {len(preview.group(LATER))}",
        f"Не удалится: {len(preview.group(NEVER))}",
        f"Сейчас: {preview.policy}",
    ]
    return "\n".join(lines) + "\n"


def write_csv(preview, out):
    writer = csv.writer(out)
    writer.writerow(CSV_COLUMNS)
    for name in (NOW, LATER, NEVER):
        for row in preview.group(name):
            writer.writerow(
                (
                    name,
                    row.account_id,
                    row.username,
                    row.telegram_id,
                    row.subscription_id,
                    row.subscription_name,
                    _moscow(row.expires_at),
                    row.days_since,
                    row.reason,
                )
            )


def _days(value):
    try:
        days = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("укажите целое число дней от 1 до 365") from None
    if not 1 <= days <= 365:
        raise argparse.ArgumentTypeError("укажите целое число дней от 1 до 365")
    return days


def parse(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m vless_shopbot_infrastructure.retention_dry_run",
        description="Кого удаление из панели удалит после окончания срока. Ничего не меняет.",
    )
    parser.add_argument(
        "--days",
        type=_days,
        help="через сколько дней после окончания удалять (по умолчанию из настроек или 7)",
    )
    parser.add_argument("--csv", action="store_true", help="все строки в формате CSV, с группой и причиной")
    return parser.parse_args(argv)


def run(db, args, out, service=None, moment=None):
    with read_only(db) as session:
        preview = preview_in(session, service or production_service(db, session), moment or now(), args.days)
    if args.csv:
        write_csv(preview, out)
    else:
        out.write(render(preview))
    return preview


def main(argv=None):
    args = parse(argv)
    from shop_bot.port.stores import StoreSettings

    db = Database(StoreSettings().postgres_url())
    try:
        run(db, args, sys.stdout)
    except (SystemExit, KeyboardInterrupt):
        raise
    except Exception as exc:
        # Driver messages can contain connection details and SQL parameters.
        logging.error("operation=retention_dry_run error_type=%s", type(exc).__name__)
        raise SystemExit(1) from None
    finally:
        db.engine.dispose()


if __name__ == "__main__":
    main()
