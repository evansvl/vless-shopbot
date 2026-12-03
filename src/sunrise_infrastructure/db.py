from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    func,
    text,
    update,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

active_transaction = ContextVar("customer_database_transaction", default=None)


def now():
    return datetime.now(UTC)


def uid():
    return str(uuid4())


class Base(DeclarativeBase):
    pass


class Account(Base):
    __tablename__ = "v5_accounts"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    email: Mapped[str | None] = mapped_column(String(320), unique=True)
    email_verified: Mapped[bool] = mapped_column(default=False)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    telegram_username: Mapped[str | None] = mapped_column(String(32), index=True)
    telegram_notifications_blocked: Mapped[bool] = mapped_column(default=False)
    unlink_warnings: Mapped[int] = mapped_column(Integer, default=0)
    unlink_warnings_total: Mapped[int] = mapped_column(Integer, default=0)
    unlink_blocked: Mapped[bool] = mapped_column(default=False)
    password_hash: Mapped[str | None] = mapped_column(Text)
    credit_balance: Mapped[Decimal] = mapped_column(Numeric(24, 6), default=0)
    credit_reserved: Mapped[Decimal] = mapped_column(Numeric(24, 6), default=0)
    credit_currency: Mapped[str | None] = mapped_column(String(3))
    credit_provenance: Mapped[str] = mapped_column(String(40), default="unverified")
    bonus_balance: Mapped[Decimal] = mapped_column(Numeric(24, 6), default=0)
    bonus_reserved: Mapped[Decimal] = mapped_column(Numeric(24, 6), default=0)
    referrer_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    legacy_consent: Mapped[dict] = mapped_column(JSON, default=dict)
    pending_promo: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Main and referral balances in kopecks (shop_0025, spec 4.13, 4.14).
    balance_kop: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    referral_balance_kop: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    # Panel name base by spec 5.4, set at the first subscription named by the rule (shop_0027).
    rw_name_base: Mapped[str | None] = mapped_column(Text)
    # Number of the customer's next subscription; it only grows (shop_0028, spec 5.4 item 2).
    next_subscription_seq: Mapped[int] = mapped_column(SmallInteger, default=1, server_default="1")
    __table_args__ = (CheckConstraint("balance_kop >= 0", name="ck_v5_accounts_balance_kop"),)


class LegalConsent(Base):
    __tablename__ = "v6_legal_consents"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    original_account_id: Mapped[int] = mapped_column(BigInteger)
    document_type: Mapped[str] = mapped_column(String(20))
    document_version: Mapped[str] = mapped_column(String(100))
    document_url: Mapped[str] = mapped_column(Text)
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    source: Mapped[str] = mapped_column(String(20))
    context: Mapped[str] = mapped_column(String(40))
    __table_args__ = (
        CheckConstraint("document_type IN ('offer', 'privacy') AND source IN ('website', 'telegram')"),
    )


class Alias(Base):
    __tablename__ = "v5_account_aliases"
    old_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    canonical_id: Mapped[int] = mapped_column(ForeignKey(Account.id))


class Product(Base):
    __tablename__ = "v5_products"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    code: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    tier_level: Mapped[int] = mapped_column(Integer)
    price: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3))
    included_devices: Mapped[int] = mapped_column(Integer)
    extra_device_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    internal_squad_uuid: Mapped[str | None] = mapped_column(String(36))
    available: Mapped[bool] = mapped_column(default=True)
    version: Mapped[int] = mapped_column(default=1)
    content: Mapped[dict] = mapped_column(JSON, default=dict)
    presentation: Mapped[dict] = mapped_column(JSON, default=dict)
    __table_args__ = (CheckConstraint("price > 0 AND included_devices > 0"),)


class Setting(Base):
    __tablename__ = "v5_settings"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)


class Subscription(Base):
    __tablename__ = "v5_subscriptions"
    # Several subscriptions per customer, numbered «#N» (shop_0028, spec 5.4 item 2).
    __table_args__ = (
        UniqueConstraint("account_id", "seq", name="uq_v5_subscriptions_account_seq"),
        CheckConstraint("seq BETWEEN 1 AND 999", name="ck_v5_subscriptions_seq"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    seq: Mapped[int] = mapped_column(SmallInteger, default=1, server_default="1")
    product_id: Mapped[str | None] = mapped_column(ForeignKey(Product.id))
    name: Mapped[str] = mapped_column(String(200), default="Моя подписка")
    status: Mapped[str] = mapped_column(String(40), default="provisioning_pending")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    devices_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    panel_uuid: Mapped[str | None] = mapped_column(String(64), unique=True)
    panel_user_id: Mapped[int | None] = mapped_column(BigInteger, unique=True)
    short_uuid: Mapped[str | None] = mapped_column(String(200), unique=True)
    connection_url: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1)
    environment: Mapped[str] = mapped_column(String(30), default="local_test")
    # Panel username by spec 5.4 and the transfer fields of `rw.user.rename` (shop_0027, row 2.5).
    rw_username: Mapped[str | None] = mapped_column(Text)
    rw_rename_step: Mapped[str | None] = mapped_column(String(16))
    rw_old_user_id: Mapped[int | None] = mapped_column(BigInteger)
    rw_old_username: Mapped[str | None] = mapped_column(Text)
    rw_old_short_uuid: Mapped[str | None] = mapped_column(Text)
    rw_old_vless_uuid: Mapped[str | None] = mapped_column(Text)
    rw_old_trojan_password: Mapped[str | None] = mapped_column(Text)
    rw_old_ss_password: Mapped[str | None] = mapped_column(Text)
    rw_old_devices: Mapped[list | None] = mapped_column(JSON)
    rw_rename: Mapped[dict | None] = mapped_column(JSON)


MAX_SUBSCRIPTION_SEQ = 999
"""The largest subscription number (spec 5.4 item 2; `vless_shopbot_core.panel_names`)."""


def take_subscription_seq(session, account_id):
    """The number of the account's new subscription, or None when 999 are already issued.

    One atomic `UPDATE … RETURNING` of `v5_accounts.next_subscription_seq` (shop_0028): it takes
    the account row lock, so concurrent new subscriptions of one customer get different numbers
    whatever the caller loaded before, and the counter only grows (spec 5.4 item 2). An `Account`
    already loaded in the session keeps its old counter value until it is refreshed.
    """
    taken = session.execute(
        update(Account)
        .where(Account.id == account_id, Account.next_subscription_seq <= MAX_SUBSCRIPTION_SEQ)
        .values(next_subscription_seq=Account.next_subscription_seq + 1)
        .returning(Account.next_subscription_seq)
        .execution_options(synchronize_session=False)
    ).scalar()
    return None if taken is None else taken - 1


class Segment(Base):
    __tablename__ = "v5_segments"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    subscription_id: Mapped[str] = mapped_column(ForeignKey(Subscription.id), index=True)
    order_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    product_id: Mapped[str] = mapped_column(ForeignKey(Product.id))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    devices: Mapped[int] = mapped_column(Integer)
    paid_value: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    price_basis: Mapped[dict] = mapped_column(JSON)
    kind: Mapped[str] = mapped_column(String(30), default="paid")


class Quote(Base):
    __tablename__ = "v5_quotes"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    subscription_id: Mapped[str | None] = mapped_column(ForeignKey(Subscription.id))
    snapshot: Mapped[dict] = mapped_column(JSON)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Order(Base):
    __tablename__ = "v5_orders"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    quote_id: Mapped[str] = mapped_column(ForeignKey(Quote.id), unique=True)
    idempotency_key: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(40), default="awaiting_payment")
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3))
    source: Mapped[str] = mapped_column(String(20), default="site")
    environment: Mapped[str] = mapped_column(String(30), default="local_test")
    subscription_id: Mapped[str | None] = mapped_column(ForeignKey(Subscription.id))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    fulfilled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The payment of spec 3.3 on an engine order (shop_0025): `kind` topup is a main balance
    # topup, `pay_method` balance an order paid from the main balance; NULL for every other.
    kind: Mapped[str | None] = mapped_column(String(16))
    pay_method: Mapped[str | None] = mapped_column(String(16))
    then_pay: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    then_pay_state: Mapped[str | None] = mapped_column(String(16))
    balance_shortfall_kop: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    refunded_kop: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    __table_args__ = (
        UniqueConstraint("account_id", "idempotency_key"),
        CheckConstraint("kind IS NULL OR kind = 'topup'", name="ck_v5_orders_kind"),
        CheckConstraint("pay_method IS NULL OR pay_method = 'balance'", name="ck_v5_orders_pay_method"),
        CheckConstraint(
            "(then_pay IS NULL) = (then_pay_state IS NULL) AND (then_pay IS NULL OR kind = 'topup')"
            " AND (then_pay_state IS NULL OR then_pay_state IN ('waiting', 'due', 'done', 'kept', 'notify'))",
            name="ck_v5_orders_then_pay",
        ),
        CheckConstraint(
            "balance_shortfall_kop >= 0 AND (coalesce(kind, '') = 'topup' OR balance_shortfall_kop = 0)",
            name="ck_v5_orders_balance_shortfall",
        ),
        CheckConstraint("refunded_kop >= 0", name="ck_v5_orders_refunded"),
        Index(
            "ix_v5_orders_then_pay_open",
            "account_id",
            postgresql_where=text("then_pay_state IN ('waiting', 'due', 'notify')"),
        ),
    )


class Payment(Base):
    __tablename__ = "v5_payments"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    provider: Mapped[str] = mapped_column(String(32))
    provider_id: Mapped[str] = mapped_column(String(128))
    terminal: Mapped[str] = mapped_column(String(64), default="synthetic")
    environment: Mapped[str] = mapped_column(String(30))
    order_id: Mapped[str] = mapped_column(ForeignKey(Order.id))
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    original_account_id: Mapped[int | None] = mapped_column(BigInteger)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3))
    fee: Mapped[Decimal | None] = mapped_column(Numeric(24, 8))
    fee_currency: Mapped[str | None] = mapped_column(String(5))
    net_usdt: Mapped[Decimal | None] = mapped_column(Numeric(24, 8))
    status: Mapped[str] = mapped_column(String(32), default="paid")
    paid_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("provider", "terminal", "environment", "provider_id"),)


class Settlement(Base):
    __tablename__ = "v5_settlements"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    payment_id: Mapped[str] = mapped_column(ForeignKey(Payment.id), index=True)
    operation_id: Mapped[str] = mapped_column(String(200), unique=True)
    fee: Mapped[Decimal | None] = mapped_column(Numeric(24, 8))
    fee_currency: Mapped[str | None] = mapped_column(String(5))
    net_usdt: Mapped[Decimal | None] = mapped_column(Numeric(24, 8))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    source: Mapped[str] = mapped_column(String(32), default="provider_confirmed")
    time_source: Mapped[str] = mapped_column(String(32), default="provider_confirmed")


class ProviderOperation(Base):
    __tablename__ = "v5_provider_operations"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    order_id: Mapped[str] = mapped_column(ForeignKey(Order.id), unique=True)
    provider_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    terminal: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(32), default="prepared")
    request: Mapped[dict] = mapped_column(JSON)
    pay_url: Mapped[str | None] = mapped_column(Text)


class Refund(Base):
    __tablename__ = "v5_refunds"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    payment_id: Mapped[str] = mapped_column(ForeignKey(Payment.id))
    operation_id: Mapped[str] = mapped_column(String(128), unique=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class RefundReview(Base):
    __tablename__ = "v6_refund_reviews"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    refund_id: Mapped[str] = mapped_column(ForeignKey(Refund.id), unique=True)
    payment_id: Mapped[str] = mapped_column(ForeignKey(Payment.id), index=True)
    segment_id: Mapped[str | None] = mapped_column(ForeignKey(Segment.id))
    state: Mapped[str] = mapped_column(String(32), default="pending")
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    resolution: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Ledger(Base):
    __tablename__ = "v5_bonus_ledger"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    operation: Mapped[str] = mapped_column(String(200), unique=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    # The bonus_ledger fields of spec 3.3 (shop_0025). `operation` stays the idempotency key;
    # rows of older versions keep these NULL and their kind follows from `operation`.
    kind: Mapped[str | None] = mapped_column(String(24))
    payment_id: Mapped[str | None] = mapped_column(ForeignKey(Order.id))
    level: Mapped[int | None] = mapped_column(SmallInteger)
    ref: Mapped[str | None] = mapped_column(Text)
    comment: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(String(64))
    __table_args__ = (
        CheckConstraint(
            "kind IS NULL OR kind IN ('referral', 'referral_reversal', 'referral_restore',"
            " 'spend', 'spend_release', 'spend_late')",
            name="ck_v5_bonus_ledger_kind",
        ),
        CheckConstraint("level IS NULL OR level BETWEEN 1 AND 3", name="ck_v5_bonus_ledger_level"),
        Index(
            "ix_v5_bonus_ledger_payment",
            "payment_id",
            postgresql_where=text("payment_id IS NOT NULL"),
        ),
    )


class Job(Base):
    __tablename__ = "v5_jobs"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    key: Mapped[str] = mapped_column(String(200), unique=True)
    kind: Mapped[str] = mapped_column(String(40))
    account_id: Mapped[int | None] = mapped_column(ForeignKey(Account.id))
    payload: Mapped[dict] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(32), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_error: Mapped[str | None] = mapped_column(String(100))


class CreditLedger(Base):
    __tablename__ = "v5_credit_ledger"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    original_account_id: Mapped[int] = mapped_column(BigInteger)
    operation: Mapped[str] = mapped_column(String(200), unique=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    currency: Mapped[str] = mapped_column(String(3))
    provenance: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Inbox(Base):
    __tablename__ = "v5_payment_inbox"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    event_key: Mapped[str] = mapped_column(String(200), unique=True)
    payload: Mapped[dict] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(32), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_error: Mapped[str | None] = mapped_column(String(100))


class Agreement(Base):
    __tablename__ = "v5_agreements"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id))
    subscription_id: Mapped[str] = mapped_column(ForeignKey(Subscription.id))
    provider_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    state: Mapped[str] = mapped_column(String(32), default="consent_pending")
    consent_amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    currency: Mapped[str] = mapped_column(String(3))
    consent: Mapped[dict] = mapped_column(JSON, default=dict)
    next_charge_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (
        Index(
            "v5_agreements_active_subscription",
            "subscription_id",
            unique=True,
            postgresql_where=text("state <> 'stopped'"),
        ),
    )


class Device(Base):
    __tablename__ = "v5_devices"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    subscription_id: Mapped[str] = mapped_column(ForeignKey(Subscription.id))
    name: Mapped[str] = mapped_column(String(200))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked: Mapped[bool] = mapped_column(default=False)
    panel_hwid: Mapped[str | None] = mapped_column(String(512))
    generation: Mapped[int] = mapped_column(Integer, default=1)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    platform: Mapped[str | None] = mapped_column(String(100))
    __table_args__ = (UniqueConstraint("subscription_id", "panel_hwid"),)


class DeviceUnlink(Base):
    __tablename__ = "v9_device_unlinks"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    original_account_id: Mapped[int] = mapped_column(BigInteger)
    subscription_id: Mapped[str] = mapped_column(ForeignKey(Subscription.id))
    device_id: Mapped[str] = mapped_column(ForeignKey(Device.id))
    generation: Mapped[int] = mapped_column(Integer, default=1)
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    unlink_mode: Mapped[str | None] = mapped_column(String(16))
    unlink_operation: Mapped[str | None] = mapped_column(String(200))
    device_name: Mapped[str | None] = mapped_column(String(200))
    __table_args__ = (
        UniqueConstraint("device_id", "generation"),
        CheckConstraint(
            "unlink_mode IS NULL OR (unlink_mode IN ('single', 'bulk') AND unlink_operation IS NOT NULL)",
            name="ck_device_unlink_provenance",
        ),
    )


class Session(Base):
    __tablename__ = "v5_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    csrf: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    email_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    mfa_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    public_id: Mapped[str | None] = mapped_column(String(64), unique=True, default=uid)
    auth_method: Mapped[str] = mapped_column(String(32), default="unknown")
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=now)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip_address: Mapped[str | None] = mapped_column(String(64))
    browser_label: Mapped[str | None] = mapped_column(String(200))


class StaffRole(Base):
    __tablename__ = "v11_staff_roles"
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), primary_key=True)
    role: Mapped[str] = mapped_column(String(20))
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    granted_by: Mapped[int | None] = mapped_column(BigInteger)
    __table_args__ = (CheckConstraint("role IN ('owner', 'admin')"),)


class AccountIdentityOperation(Base):
    __tablename__ = "v11_identity_operations"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    session_id: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(32), default="pending")
    old_email: Mapped[str | None] = mapped_column(String(320))
    old_telegram_id: Mapped[int | None] = mapped_column(BigInteger)
    new_email: Mapped[str | None] = mapped_column(String(320))
    secret_hash: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)


class Notification(Base):
    __tablename__ = "v11_notifications"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    event_key: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(200))
    audience: Mapped[str] = mapped_column(String(20), default="account", server_default="account")
    body: Mapped[str] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(String(20), default="info")
    target: Mapped[str | None] = mapped_column(String(300))
    nodes: Mapped[list] = mapped_column(JSON, default=list)
    actions: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("account_id", "event_key"),)


class NotificationDelivery(Base):
    __tablename__ = "v11_notification_deliveries"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    notification_id: Mapped[str] = mapped_column(ForeignKey(Notification.id), index=True)
    channel: Mapped[str] = mapped_column(String(20))
    recipient: Mapped[str] = mapped_column(String(512))
    state: Mapped[str] = mapped_column(String(32), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(100))
    __table_args__ = (UniqueConstraint("notification_id", "channel", "recipient"),)


class PanelEvent(Base):
    __tablename__ = "v11_panel_events"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    event_key: Mapped[str] = mapped_column(String(200), unique=True)
    kind: Mapped[str] = mapped_column(String(100))
    panel_user_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    subscription_id: Mapped[str | None] = mapped_column(ForeignKey(Subscription.id), index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    state: Mapped[str] = mapped_column(String(32), default="pending")
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(100))


class PanelObservation(Base):
    __tablename__ = "v11_panel_observations"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    subscription_id: Mapped[str | None] = mapped_column(ForeignKey(Subscription.id), index=True)
    kind: Mapped[str] = mapped_column(String(20), default="user")
    resource_id: Mapped[str] = mapped_column(String(100))
    status: Mapped[str | None] = mapped_column(String(40))
    traffic_bytes: Mapped[int | None] = mapped_column(BigInteger)
    traffic_limit_bytes: Mapped[int | None] = mapped_column(BigInteger)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_error: Mapped[str | None] = mapped_column(String(100))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    __table_args__ = (UniqueConstraint("kind", "resource_id"),)


class CampaignVisit(Base):
    __tablename__ = "v11_campaign_visits"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    campaign_id: Mapped[str] = mapped_column(String(100), index=True)
    visitor_hash: Mapped[str] = mapped_column(String(64))
    secret_hash: Mapped[str] = mapped_column(String(64), unique=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey(Account.id), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("campaign_id", "visitor_hash"),)


class AdminAuthenticator(Base):
    __tablename__ = "v10_admin_authenticators"
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), primary_key=True)
    secret_ciphertext: Mapped[str | None] = mapped_column(Text)
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pending_ciphertext: Mapped[str | None] = mapped_column(Text)
    pending_session_id: Mapped[str | None] = mapped_column(String(64))
    pending_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_totp_step: Mapped[int | None] = mapped_column(BigInteger)
    trusted_ip_digest: Mapped[str | None] = mapped_column(String(64))
    trust_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        CheckConstraint("(secret_ciphertext IS NULL) = (activated_at IS NULL)", name="ck_mfa_active"),
        CheckConstraint(
            "(pending_ciphertext IS NULL AND pending_session_id IS NULL AND pending_expires_at IS NULL) "
            "OR (pending_ciphertext IS NOT NULL AND pending_session_id IS NOT NULL AND pending_expires_at IS NOT NULL)",
            name="ck_mfa_pending",
        ),
        CheckConstraint("(trusted_ip_digest IS NULL) = (trust_verified_at IS NULL)", name="ck_mfa_trust"),
    )


class Challenge(Base):
    __tablename__ = "v5_challenges"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    email: Mapped[str] = mapped_column(String(320))
    digest: Mapped[str] = mapped_column(String(64))
    context: Mapped[str] = mapped_column(String(128))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used: Mapped[bool] = mapped_column(default=False)


class Audit(Base):
    __tablename__ = "v5_audit"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    actor_id: Mapped[int | None] = mapped_column(BigInteger)
    action: Mapped[str] = mapped_column(String(80))
    target: Mapped[str] = mapped_column(String(200))
    reason: Mapped[str] = mapped_column(String(500))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    # Migration shop_0024: the operations queue journal reads by action.
    __table_args__ = (
        Index("ix_v5_audit_action_created_at", "action", "created_at"),
        Index("ix_v5_audit_action_target", "action", "target"),
    )


class Block(Base):
    __tablename__ = "v5_security_blocks"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    context: Mapped[str] = mapped_column(String(128), index=True)
    rule: Mapped[str] = mapped_column(String(64))
    count: Mapped[int] = mapped_column(Integer)
    threshold: Mapped[int] = mapped_column(Integer)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MergeProof(Base):
    __tablename__ = "v5_merge_proofs"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    source_id: Mapped[int] = mapped_column(ForeignKey(Account.id))
    target_id: Mapped[int] = mapped_column(ForeignKey(Account.id))
    secret_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used: Mapped[bool] = mapped_column(default=False)


class LegacyIssue(Base):
    __tablename__ = "v5_legacy_issues"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    source_table: Mapped[str] = mapped_column(String(80))
    source_id: Mapped[str] = mapped_column(String(128))
    reason: Mapped[str] = mapped_column(String(100))
    __table_args__ = (UniqueConstraint("source_table", "source_id", "reason"),)


class PromoUse(Base):
    __tablename__ = "v5_promo_uses"
    order_id: Mapped[str] = mapped_column(ForeignKey(Order.id), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    code: Mapped[str] = mapped_column(String(40), index=True)
    state: Mapped[str] = mapped_column(String(20), default="reserved")


class PromoClaim(Base):
    __tablename__ = "v6_promo_claims"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id), index=True)
    code: Mapped[str] = mapped_column(String(40), index=True)
    segment_id: Mapped[str] = mapped_column(ForeignKey(Segment.id), unique=True)
    result: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("account_id", "code"),)


class RecurringCycle(Base):
    __tablename__ = "v5_recurring_cycles"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    agreement_id: Mapped[str] = mapped_column(ForeignKey(Agreement.id))
    cycle_number: Mapped[int] = mapped_column(Integer)
    order_id: Mapped[str] = mapped_column(ForeignKey(Order.id), unique=True)
    provider_payment_id: Mapped[str] = mapped_column(String(128), unique=True)
    state: Mapped[str] = mapped_column(String(30), default="pending")
    __table_args__ = (UniqueConstraint("agreement_id", "cycle_number"),)


class LegacyPurchase(Base):
    __tablename__ = "v5_legacy_purchases"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[int | None] = mapped_column(ForeignKey(Account.id), index=True)
    original_account_id: Mapped[int] = mapped_column(BigInteger)
    amount: Mapped[Decimal] = mapped_column(Numeric(24, 6))
    status: Mapped[str] = mapped_column(String(40))
    item_name: Mapped[str] = mapped_column(Text)
    raw_date: Mapped[str | None] = mapped_column(String(64))
    provider: Mapped[str | None] = mapped_column(String(80))
    invoice_id: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(80), default="legacy_unverified_accounting")


class RecurringAttempt(Base):
    __tablename__ = "v5_recurring_attempts"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    agreement_id: Mapped[str] = mapped_column(ForeignKey(Agreement.id), index=True)
    cycle_number: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(32))
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


LEDGER_ID = BigInteger().with_variant(Integer, "sqlite")


class BalanceLedger(Base):
    """`balance_ledger` of spec 3.3: the main balance; the sum of a customer's rows is
    `v5_accounts.balance_kop` (shop_0025)."""

    __tablename__ = "v5_balance_ledger"
    id: Mapped[int] = mapped_column(LEDGER_ID, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id))
    kind: Mapped[str] = mapped_column(String(16))
    amount_kop: Mapped[int] = mapped_column(BigInteger)
    payment_id: Mapped[str | None] = mapped_column(ForeignKey(Order.id))
    ref: Mapped[str | None] = mapped_column(Text)
    comment: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (
        CheckConstraint("amount_kop <> 0", name="ck_v5_balance_ledger_amount"),
        CheckConstraint(
            "(kind IN ('topup', 'refund', 'dispute_won') AND amount_kop > 0)"
            " OR (kind IN ('charge', 'reversal') AND amount_kop < 0) OR kind = 'adjustment'",
            name="ck_v5_balance_ledger_kind",
        ),
        CheckConstraint("(kind = 'adjustment') = (payment_id IS NULL)", name="ck_v5_balance_ledger_payment"),
        CheckConstraint(
            "kind <> 'adjustment' OR trim(coalesce(comment, '')) <> ''",
            name="ck_v5_balance_ledger_comment",
        ),
        CheckConstraint(
            "kind NOT IN ('refund', 'reversal', 'dispute_won', 'adjustment') OR coalesce(ref, '') <> ''",
            name="ck_v5_balance_ledger_ref",
        ),
        Index(
            "uq_v5_balance_ledger_event",
            "payment_id",
            "kind",
            func.coalesce(text("ref"), ""),
            unique=True,
            postgresql_where=text("payment_id IS NOT NULL"),
        ),
        Index(
            "uq_v5_balance_ledger_adjustment",
            "account_id",
            func.coalesce(text("ref"), ""),
            unique=True,
            postgresql_where=text("kind = 'adjustment'"),
        ),
        Index("ix_v5_balance_ledger_history", "account_id", text("created_at DESC"), text("id DESC")),
    )


class PaymentRefundEvent(Base):
    """`payment_refund_events` of spec 3.3: one provider refund or dispute event of a topup or
    of a payment with referral accruals (shop_0025). Amounts are in the payment's own unit."""

    __tablename__ = "v5_payment_refund_events"
    id: Mapped[int] = mapped_column(LEDGER_ID, primary_key=True, autoincrement=True)
    payment_id: Mapped[str] = mapped_column(ForeignKey(Order.id))
    kind: Mapped[str] = mapped_column(String(16))
    ref: Mapped[str] = mapped_column(Text)
    amount_kop: Mapped[int] = mapped_column(BigInteger)
    reversed_kop: Mapped[int] = mapped_column(BigInteger)
    shortfall_kop: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (
        UniqueConstraint("payment_id", "ref", name="uq_v5_payment_refund_events_ref"),
        CheckConstraint(
            "kind IN ('refund', 'dispute', 'dispute_won')", name="ck_v5_payment_refund_events_kind"
        ),
        CheckConstraint(
            "ref <> '' AND amount_kop > 0 AND reversed_kop >= 0 AND shortfall_kop >= 0"
            " AND reversed_kop + shortfall_kop <= amount_kop",
            name="ck_v5_payment_refund_events_amounts",
        ),
    )


class WithdrawalRequest(Base):
    """`withdrawal_requests` of spec 3.3: a request to pay out the referral balance."""

    __tablename__ = "v5_withdrawal_requests"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id))
    request_key: Mapped[str] = mapped_column(String(128))
    method: Mapped[str] = mapped_column(String(16))
    details_enc: Mapped[bytes] = mapped_column(LargeBinary)
    details_hint: Mapped[str] = mapped_column(Text)
    amount_kop: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    flags: Mapped[list] = mapped_column(JSON, default=list)
    reason: Mapped[str | None] = mapped_column(Text)
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The request key of the decision: a repeated «Отменить заявку» returns the same result.
    decided_key: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (
        UniqueConstraint("account_id", "request_key", name="uq_v5_withdrawal_requests_key"),
        CheckConstraint(
            "method IN ('sbp', 'card', 'usdt_trc20', 'ton')", name="ck_v5_withdrawal_requests_method"
        ),
        CheckConstraint("amount_kop > 0", name="ck_v5_withdrawal_requests_amount"),
        CheckConstraint(
            "status IN ('pending', 'paid', 'rejected', 'cancelled')",
            name="ck_v5_withdrawal_requests_status",
        ),
        Index(
            "uq_v5_withdrawal_requests_pending",
            "account_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index("ix_v5_withdrawal_requests_status", "status", "created_at"),
    )


class ReferralLedger(Base):
    """`referral_ledger` of spec 3.3: the referral balance; the sum of a customer's rows is
    `v5_accounts.referral_balance_kop` (shop_0025)."""

    __tablename__ = "v5_referral_ledger"
    id: Mapped[int] = mapped_column(LEDGER_ID, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id))
    kind: Mapped[str] = mapped_column(String(16))
    amount_kop: Mapped[int] = mapped_column(BigInteger)
    level: Mapped[int | None] = mapped_column(SmallInteger)
    payment_id: Mapped[str | None] = mapped_column(ForeignKey(Order.id))
    withdrawal_id: Mapped[str | None] = mapped_column(ForeignKey(WithdrawalRequest.id))
    ref: Mapped[str | None] = mapped_column(Text)
    comment: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (
        CheckConstraint(
            "(kind IN ('reward', 'restore', 'release') AND amount_kop > 0)"
            " OR (kind IN ('reversal', 'hold') AND amount_kop < 0)",
            name="ck_v5_referral_ledger_kind",
        ),
        CheckConstraint(
            "(kind IN ('reward', 'reversal', 'restore') AND level BETWEEN 1 AND 3"
            " AND payment_id IS NOT NULL AND withdrawal_id IS NULL)"
            " OR (kind IN ('hold', 'release') AND withdrawal_id IS NOT NULL"
            " AND payment_id IS NULL AND level IS NULL)",
            name="ck_v5_referral_ledger_fields",
        ),
        CheckConstraint(
            "(kind IN ('reversal', 'restore') AND coalesce(ref, '') <> '')"
            " OR (kind NOT IN ('reversal', 'restore') AND ref IS NULL)",
            name="ck_v5_referral_ledger_ref",
        ),
        Index(
            "uq_v5_referral_ledger_payment",
            "payment_id",
            "kind",
            "account_id",
            func.coalesce(text("level"), 0),
            func.coalesce(text("ref"), ""),
            unique=True,
            postgresql_where=text("payment_id IS NOT NULL"),
        ),
        Index(
            "uq_v5_referral_ledger_withdrawal",
            "withdrawal_id",
            "kind",
            unique=True,
            postgresql_where=text("withdrawal_id IS NOT NULL"),
        ),
        Index("ix_v5_referral_ledger_account", "account_id", text("id DESC")),
    )


class PayoutDetail(Base):
    """`payout_details` of spec 3.3: encrypted payout details with a visible hint."""

    __tablename__ = "v5_payout_details"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    account_id: Mapped[int] = mapped_column(ForeignKey(Account.id))
    method: Mapped[str] = mapped_column(String(16))
    details_enc: Mapped[bytes] = mapped_column(LargeBinary)
    details_hint: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (
        UniqueConstraint("account_id", "method", name="uq_v5_payout_details_method"),
        CheckConstraint("method IN ('sbp', 'card', 'usdt_trc20', 'ton')", name="ck_v5_payout_details_method"),
    )


class Database:
    def __init__(self, url):
        self.engine = create_engine(url, pool_pre_ping=True, hide_parameters=True)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    @contextmanager
    def transaction(self):
        with self.sessions() as session, session.begin():
            token = active_transaction.set((self, session))
            try:
                yield session
            finally:
                active_transaction.reset(token)
