"""Read/write adapters for the existing Flask templates and shared customer services."""

import hashlib
import json
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import func, or_, select, text

from shop_bot.core.exceptions import ServiceError
from shop_bot.db.catalog import validate_plan
from vless_shopbot_infrastructure.db import (
    Account,
    Block,
    Order,
    Payment,
    Product,
    Quote,
    Setting,
    Subscription,
    now,
)


class Web:
    def __init__(self, runtime):
        self.runtime, self.db = runtime, runtime.db

    def actor(self):
        if self.runtime.commerce is None:
            raise ServiceError("Сначала настройте Telegram и Remnawave в разделе настроек.")
        return self.runtime.commerce.resolve_telegram(int(self.runtime.settings.owner_id))["id"]

    @staticmethod
    def plan(product):
        periods = product.presentation.get("periods") or [
            {"days": 30, "months": 1, "discount_percent": "0"}
        ]
        days = product.presentation.get("base_period_days") or periods[0]["days"]
        return dict(
            plan_id=product.id,
            plan_name=product.name,
            months=max(1, days // 30),
            base_period_days=days,
            price=product.price,
            price_minor=int(product.price * 100),
            device_limit=product.included_devices,
            traffic_limit_bytes=0,
            internal_squads=json.dumps(
                [product.internal_squad_uuid] if product.internal_squad_uuid else []
            ),
            enabled=product.available,
            description=product.description,
            tier_level=product.tier_level,
            extra_device_price=product.extra_device_price,
            periods_text="\n".join(
                f"{p['days']}:{p['months']}:{p['discount_percent']}" for p in periods
            ),
        )

    def plans(self, enabled_only=True):
        with self.db.transaction() as session:
            query = select(Product).order_by(Product.tier_level, Product.id)
            if enabled_only:
                query = query.where(Product.available.is_(True))
            return [self.plan(row) for row in session.scalars(query)]

    def get_plan(self, identifier):
        with self.db.transaction() as session:
            row = session.get(Product, str(identifier))
            return self.plan(row) if row else None

    def save_plan(self, values, request_key):
        name, months, price, traffic, devices, squads = validate_plan(values)
        if traffic != 0 or not 1 <= devices <= 100 or len(squads) != 1 or months * 30 > 730:
            raise ServiceError(
                "Укажите один внутренний сквад, от 1 до 100 устройств и срок до 24 месяцев. Этот каталог использует безлимитный трафик."
            )
        identifier = str(values.get("plan_id") or uuid4())
        try:
            base_days = int(values.get("base_period_days") or months * 30)
            periods = [{"days": base_days, "months": 1, "discount_percent": "0"}]
            if values.get("periods_text", "").strip():
                periods = []
                for line in values["periods_text"].splitlines():
                    days, multiplier, discount = line.strip().split(":")
                    periods.append(
                        {
                            "days": int(days),
                            "months": int(multiplier),
                            "discount_percent": str(Decimal(discount)),
                        }
                    )
            rank = int(values.get("tier_level") or len(self.plans(False)) + 1)
            extra = values.get("extra_device_price", "").strip() or None
            patch = dict(
                name=name,
                price=str(price),
                currency="RUB",
                included_devices=devices,
                internal_squad_uuid=squads[0],
                available=True,
                tier_level=rank,
                description=values.get("description", ""),
                periods=periods,
                base_period_days=base_days,
                extra_device_price=extra,
            )
            actor = self.actor()
            with self.db.engine.connect() as lock:
                lock.execute(
                    text("SELECT pg_advisory_lock(hashtextextended(:key,0))"),
                    {"key": "tariff-save:" + hashlib.sha256(request_key.encode()).hexdigest()[:48]},
                )
                lock.commit()
                try:
                    with self.db.transaction() as session:
                        prior = session.get(
                            Setting,
                            "tariff-save:" + hashlib.sha256(request_key.encode()).hexdigest()[:48],
                        )
                        if prior:
                            return prior.value["id"]
                    if values.get("plan_id"):
                        self.runtime.console.bot_product_save(
                            actor,
                            identifier,
                            patch,
                            "Изменение тарифа через панель",
                            confirmed=True,
                        )
                    else:
                        code = "plan_" + hashlib.sha256(request_key.encode()).hexdigest()[:40]
                        with self.db.transaction() as session:
                            existing = session.scalar(select(Product).where(Product.code == code))
                            identifier = existing.id if existing else None
                        if identifier is None:
                            patch["code"] = code
                            result = self.runtime.console.bot_product_save(
                                actor, None, patch, "Создание тарифа через панель", confirmed=True
                            )
                            identifier = result["id"]
                    with self.db.transaction() as session:
                        session.add(
                            Setting(
                                key="tariff-save:"
                                + __import__("hashlib")
                                .sha256(request_key.encode())
                                .hexdigest()[:48],
                                value={"id": identifier},
                            )
                        )
                finally:
                    lock.execute(
                        text("SELECT pg_advisory_unlock(hashtextextended(:key,0))"),
                        {
                            "key": "tariff-save:"
                            + hashlib.sha256(request_key.encode()).hexdigest()[:48]
                        },
                    )
                    lock.commit()
            self.runtime.refresh_mappings()
            return identifier
        except (ValueError, TypeError, ArithmeticError) as error:
            raise ServiceError("Проверьте параметры тарифа и сроки оплаты.") from error

    def disable_plan(self, identifier):
        self.runtime.console.bot_product_save(
            self.actor(),
            str(identifier),
            {"available": False},
            "Отключение тарифа через панель",
            confirmed=True,
        )

    def statistics(self):
        from shop_bot.port.models import Checkout

        with self.db.transaction() as session:
            revenue = session.scalar(
                select(func.coalesce(func.sum(Payment.amount), 0)).where(Payment.status == "paid")
            )
            return dict(
                users=session.scalar(select(func.count()).select_from(Account)),
                revenue=revenue,
                subscriptions=session.scalar(select(func.count()).select_from(Subscription)),
                plans=session.scalar(
                    select(func.count()).select_from(Product).where(Product.available.is_(True))
                ),
                paid=session.scalar(
                    select(func.count())
                    .select_from(Checkout)
                    .where(Checkout.state.in_(["paid", "provisioning"]))
                ),
                fulfilled=session.scalar(
                    select(func.count()).select_from(Checkout).where(Checkout.state == "fulfilled")
                ),
                review=session.scalar(
                    select(func.count()).select_from(Checkout).where(Checkout.review.is_(True))
                ),
            )

    def users(self, query=""):
        with self.db.transaction() as session:
            statement = select(Account).order_by(Account.created_at.desc()).limit(200)
            if query:
                statement = statement.where(
                    or_(
                        Account.telegram_username.ilike(query.lstrip("@")),
                        Account.telegram_id == int(query) if query.isdecimal() else False,
                        Account.id == int(query) if query.isdecimal() else False,
                    )
                )
            result = []
            for account in session.scalars(statement):
                banned = session.scalar(
                    select(Block.id).where(
                        Block.context == "account:" + str(account.id),
                        Block.revoked_at.is_(None),
                        Block.ends_at > now(),
                    )
                )
                spent = session.scalar(
                    select(func.coalesce(func.sum(Payment.amount), 0)).where(
                        Payment.account_id == account.id, Payment.status == "paid"
                    )
                )
                result.append(
                    dict(
                        id=account.id,
                        telegram_id=account.telegram_id,
                        username=account.telegram_username,
                        registration_date=account.created_at,
                        total_spent=spent,
                        is_banned=bool(banned),
                        referral_balance=account.bonus_balance,
                        referral_balance_all=account.bonus_balance,
                        trial_used=False,
                        referred_by=None,
                    )
                )
            return result

    def keys(self, telegram_id):
        with self.db.transaction() as session:
            result = []
            for row in session.scalars(
                select(Subscription).join(Account).where(Account.telegram_id == telegram_id)
            ):
                product = session.get(Product, row.product_id) if row.product_id else None
                result.append(
                    dict(
                        key_id=row.id,
                        user_id=telegram_id,
                        email=row.name,
                        plan_name=product.name if product else row.name,
                        service_name=product.name if product else row.name,
                        remote_username=None,
                        expiry_date=row.expires_at.isoformat() if row.expires_at else None,
                        key_url=row.connection_url,
                        remnawave_user_id=row.panel_user_id,
                        status=row.status,
                    )
                )
            return result

    def latest_transaction(self, telegram_id):
        with self.db.transaction() as session:
            payment, order = session.execute(
                select(Payment, Order)
                .join(Order, Order.id == Payment.order_id)
                .join(Account, Account.id == Payment.account_id)
                .where(Account.telegram_id == telegram_id, Payment.status == "paid")
                .order_by(Payment.paid_at.desc())
                .limit(1)
            ).first() or (None, None)
            if not payment:
                return None
            quote = session.get(Quote, order.quote_id)
            return dict(
                metadata=json.dumps({"plan_name": quote.snapshot.get("product_name", "N/A")}),
                amount_rub=payment.amount,
                created_date=payment.paid_at.isoformat(),
            )

    def referrals(self, page=1):
        rows = self.runtime.console.bot_referrals(self.actor(), page=page)
        return [
            dict(
                telegram_id=row.get("telegram_id"),
                username=row.get("username"),
                invited=row.get("invited_users", 0),
                reward=Decimal(row.get("rewards", "0")),
            )
            for row in rows.get("items", [])
        ]

    def transactions(self, page, per_page):
        with self.db.transaction() as session:
            total = session.scalar(select(func.count()).select_from(Payment))
            records = []
            for payment, account, order in session.execute(
                select(Payment, Account, Order)
                .join(Account, Payment.account_id == Account.id)
                .join(Order, Payment.order_id == Order.id)
                .order_by(Payment.paid_at.desc())
                .offset((page - 1) * per_page)
                .limit(per_page)
            ):
                quote = session.get(Quote, order.quote_id)
                records.append(
                    dict(
                        transaction_id=payment.id,
                        payment_id=payment.provider_id,
                        user_id=account.telegram_id,
                        username=account.telegram_username,
                        status=payment.status,
                        amount_rub=payment.amount,
                        payment_method=payment.provider,
                        created_date=payment.paid_at,
                        service_name=quote.snapshot.get("product_name"),
                        plan_name=quote.snapshot.get("product_name"),
                    )
                )
            return records, total

    def charts(self, days=30):
        result = {"users": {}, "keys": {}}
        with self.db.transaction() as session:
            for account in session.scalars(
                select(Account).where(Account.created_at >= now() - timedelta(days=days))
            ):
                day = account.created_at.date().isoformat()
                result["users"][day] = result["users"].get(day, 0) + 1
        return result

    def ban(self, telegram_id, enabled):
        with self.db.transaction() as session:
            account = session.scalar(
                select(Account).where(Account.telegram_id == telegram_id).with_for_update()
            )
            if not account:
                raise ServiceError("Пользователь не найден.")
            for row in session.scalars(
                select(Block).where(
                    Block.context == "account:" + str(account.id), Block.revoked_at.is_(None)
                )
            ):
                row.revoked_at = now()
            if enabled:
                session.add(
                    Block(
                        context="account:" + str(account.id),
                        rule="admin_ban",
                        count=1,
                        threshold=1,
                        ends_at=now() + timedelta(days=36500),
                    )
                )

    def broadcasts(self):
        result = self.runtime.console.bot_broadcast_list(self.actor(), limit=20)
        return [
            dict(
                row,
                recipients=row.get("recipient_count", 0),
                sent=row.get("delivered_count", 0),
                failed=row.get("blocked_count", 0),
                uncertain=row.get("unknown_count", 0),
                pending=row.get("waiting_count", 0),
            )
            for row in result["items"]
        ]

    def broadcast(self, identifier, payload):
        from uuid import UUID

        from vless_shopbot_core.telegram_content import telegram_html_to_content
        from vless_shopbot_infrastructure.broadcasts import BroadcastService

        identifier = str(UUID(identifier))
        service = BroadcastService(self.runtime.commerce, self.runtime.settings)
        result = service.create(
            self.actor(),
            telegram_html_to_content(payload["text"]),
            "Рассылка через панель",
            request_key="site:" + identifier,
        )
        service.start(self.actor(), result["id"], "Подтверждена отправка через панель")
        return result["id"]
