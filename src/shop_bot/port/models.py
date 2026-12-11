"""Payment transport state belongs to the same database as customer commerce."""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from vless_shopbot_infrastructure.db import Base, Order, now, uid


class Checkout(Base):
    __tablename__ = "shop_checkouts"
    id: Mapped[str] = mapped_column(ForeignKey(Order.id), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32))
    context: Mapped[str] = mapped_column(String(64))
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    provider_amount: Mapped[int | None] = mapped_column(BigInteger)
    provider_currency: Mapped[str | None] = mapped_column(String(3))
    external_id: Mapped[str | None] = mapped_column(String(128))
    url: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(40), default="prepared", index=True)
    review: Mapped[bool] = mapped_column(default=False)
    provider_status: Mapped[str | None] = mapped_column(String(40))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_error: Mapped[str | None] = mapped_column(String(100))
    __table_args__ = (UniqueConstraint("provider", "external_id"),)


class CheckoutEvent(Base):
    __tablename__ = "shop_checkout_events"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=uid)
    checkout_id: Mapped[str] = mapped_column(ForeignKey(Checkout.id), index=True)
    status: Mapped[str] = mapped_column(String(40))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("checkout_id", "status"),)
