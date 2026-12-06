"""One shared customer runtime for Telegram, existing web routes and recovery."""

import asyncio
import logging
from urllib.parse import urlsplit

from redis import Redis
from redis.asyncio import Redis as AsyncRedis
from sqlalchemy import select

from shop_bot.integrations.payments import CHECKOUT_PROVIDERS
from shop_bot.port.commerce import Commerce
from shop_bot.port.importer import initialize
from shop_bot.port.payments import Payments
from shop_bot.port.settings import ApplicationPolicy, startup_reason, website_settings
from shop_bot.port.stores import StoreSettings
from shop_bot.standalone.safety import ProductionBotSafety
from sunrise_bot.adapter import BotApplication
from sunrise_infrastructure.accounts import Accounts
from sunrise_infrastructure.admin import Admin
from sunrise_infrastructure.bot_admin import BotAdmin
from sunrise_infrastructure.customer_operations import CustomerOperations
from sunrise_infrastructure.db import Database, Product, Quote, Segment, Setting
from sunrise_infrastructure.migrations import upgrade
from sunrise_infrastructure.notifications import NotificationService
from sunrise_infrastructure.panel_events import PanelEvents
from sunrise_infrastructure.panel_v3 import RemnawaveProduction
from sunrise_infrastructure.security import NamespacedRedis, RateGuard

log = logging.getLogger(__name__)


class Runtime:
    def __init__(self, stores=None):
        self.stores = stores or StoreSettings()
        self.db = Database(self.stores.postgres_url())
        upgrade(self.db.engine)
        self.instance_id = initialize(self.db)
        from shop_bot.port.configuration import Configuration
        from shop_bot.port.context import install

        self.configuration = Configuration(self.db)
        install(self)
        from shop_bot.port.lifecycle import Lifecycle

        self.lock = Lifecycle()
        self.settings = self.commerce = self.application = self.panel = self.redis = None
        from shop_bot.db.settings import get_setting
        from shop_bot.port.web import Web

        self.web = Web(self)
        if all(
            get_setting(key)
            for key in (
                "telegram_bot_token",
                "admin_telegram_id",
                "remnawave_base_url",
                "remnawave_api_token",
            )
        ):
            try:
                self.configure()
            except Exception as error:
                log.error(
                    "operation=customer_configuration error_type=%s reason=%s",
                    type(error).__name__,
                    startup_reason(error),
                )
                self.commerce = None

    def configure(self):
        with self.lock.write():
            self._configure()

    def _configure(self):
        from shop_bot.db.settings import get_setting

        settings = website_settings(self.instance_id, self.stores)
        redis = Redis.from_url(settings.redis_url, socket_timeout=5, socket_connect_timeout=5)
        redis.ping()
        from types import SimpleNamespace

        candidate = SimpleNamespace(settings=settings, redis=redis)
        try:
            origin = urlsplit(candidate.settings.panel_base_url)
            hosts = {
                origin.hostname,
                *(
                    value.strip()
                    for value in (get_setting("remnawave_subscription_hosts") or "").split(",")
                    if value.strip()
                ),
            }
            candidate.settings.panel_subscription_allowed_hosts = sorted(hosts)
            from uuid import UUID

            nodes = [
                str(UUID(value.strip()))
                for value in (get_setting("remnawave_node_uuids") or "").split(",")
                if value.strip()
            ]
            candidate.policy = ApplicationPolicy(
                candidate.settings, self.db, subscription_hosts=sorted(hosts), nodes=nodes
            )
            object.__setattr__(candidate.settings, "_runtime_policy", candidate.policy)
            candidate.redis = redis
            candidate.guard = RateGuard(
                NamespacedRedis(candidate.redis, candidate.policy.scope.redis.key_prefix)
            )
            candidate.panel = RemnawaveProduction(
                runtime_policy=candidate.policy, token=candidate.settings.panel_token
            )
            candidate.accounts = Accounts(self.db, candidate.guard, candidate.settings)
            candidate.commerce = Commerce(
                self.db,
                accounts=candidate.accounts,
                panel_provider=candidate.panel,
                public_settings=candidate.settings,
                owner_id=candidate.settings.owner_id,
                referral_bot_url=candidate.settings.bot_url,
            )
            candidate.payments = Payments(candidate.commerce)
            candidate.commerce.payments = candidate.payments
            candidate.commerce.trial_runtime = self
            candidate.admin = Admin(
                candidate.commerce, candidate.guard, accounts=candidate.accounts
            )
            # Production owner alerts are delivered only to the configured owner.
            # The inherited test-recipient list is intentionally empty in production.
            candidate.console = BotAdmin(
                candidate.admin,
                candidate.settings,
                telegram_recipient_allowlist=(candidate.settings.owner_id,),
            )
            candidate.admin.bot_console = candidate.console
            candidate.notifications = NotificationService(self.db, candidate.settings)
            candidate.events = PanelEvents(
                self.db, candidate.panel, candidate.settings, notifications=candidate.notifications
            )
            candidate.customer = CustomerOperations(candidate.commerce, candidate.events)
            self._initialize_methods()
            self._initialize_theme()
            self.refresh_mappings(candidate)
            candidate.application = None
        except BaseException:
            if getattr(candidate, "panel", None):
                candidate.panel.client.close()
            redis.close()
            raise
        old_panel, old_redis = self.panel, self.redis
        self.__dict__.update(vars(candidate))
        if old_panel:
            old_panel.client.close()
        if old_redis:
            old_redis.close()

    def _initialize_methods(self):
        with self.db.transaction() as session:
            setting = session.get(Setting, "payment_methods")
            previous = setting.value if setting and isinstance(setting.value, dict) else {}
            prior_methods = previous.get("methods", [])
            if not isinstance(prior_methods, list):
                prior_methods = []
            normalized = []
            for name, module in CHECKOUT_PROVIDERS.items():
                old = next(
                    (
                        item
                        for item in prior_methods
                        if isinstance(item, dict) and item.get("id") == name
                    ),
                    {},
                )
                normalized.append(
                    {
                        "id": name,
                        "label": module.LABEL,
                        "provider": name,
                        "provider_method": name,
                        "discount_percent": old.get("discount_percent", "0")
                        if isinstance(old.get("discount_percent", "0"), str)
                        else "0",
                        "enabled": old.get("enabled", True)
                        if type(old.get("enabled", True)) is bool
                        else True,
                        "currencies": ["RUB"]
                        if name == "telegram_stars"
                        else old.get("currencies", ["RUB"])
                        if isinstance(old.get("currencies", ["RUB"]), list)
                        else ["RUB"],
                        "mapping_contract": old.get("mapping_contract", "gateway-v1")
                        if isinstance(old.get("mapping_contract", "gateway-v1"), str)
                        else "gateway-v1",
                    }
                )
            minimum = previous.get("minimum_subscription_amount", "0.01")
            if not isinstance(minimum, str):
                minimum = "0.01"
            version = max(
                1,
                previous.get("version", 1) if type(previous.get("version", 1)) is int else 1,
            )
            value = {
                "version": version,
                "minimum_subscription_amount": minimum,
                "methods": normalized,
            }
            if setting is None:
                session.add(Setting(key="payment_methods", value=value))
            elif setting.value != value:
                value["version"] = version + 1
                setting.value = value

    def refresh_mappings(self, target=None):
        with self.db.transaction() as session:
            squads = {
                value for value in session.scalars(select(Product.internal_squad_uuid)) if value
            }
            for model, column in ((Quote, Quote.snapshot), (Segment, Segment.price_basis)):
                for snapshot in session.scalars(select(column)):
                    squads.update(
                        value for value in snapshot.get("panel_mappings", {}).values() if value
                    )
        target = target or self
        target.policy.scope.panel.internal_squads = sorted(squads)
        target.panel.squads = squads

    def _initialize_theme(self):
        from shop_bot.bot.appearance import ICONS
        from sunrise_bot.theme import ICONS as FALLBACKS

        aliases = {
            "bonuses": "bonus",
            "promo": "bonus",
            "help": "help",
            "history": "stats",
            "main": "home",
            "admin_stats": "stats",
            "admin_referrals": "referrals",
        }
        icons = {
            name: {
                "custom_emoji_id": ICONS[aliases.get(name, name)],
                "fallback": FALLBACKS.get(name, "🔹"),
            }
            for name in (*ICONS.keys(), *aliases.keys())
            if aliases.get(name, name) in ICONS
        }
        with self.db.transaction() as session:
            setting = session.get(Setting, "telegram_theme")
            if setting is None:
                session.add(Setting(key="telegram_theme", value={"icons": icons, "styles": {}}))
                return
            theme = setting.value if isinstance(setting.value, dict) else {}
            configured = theme.get("icons") if isinstance(theme.get("icons"), dict) else {}
            missing = {name: icon for name, icon in icons.items() if name not in configured}
            if missing:
                setting.value = {**theme, "icons": {**configured, **missing}}

    def application_for(self, bot):
        from shop_bot.standalone.settings import live_channel

        conversations = AsyncRedis.from_url(
            self.settings.redis_url, socket_timeout=5, socket_connect_timeout=5
        )
        application = BotApplication(
            bot,
            self.commerce,
            ProductionBotSafety(self.policy, live_channel(self.db)),
            accounts=self.accounts,
            admin=self.admin,
            admin_console=self.console,
            customer_operations=self.customer,
            instance=self.settings.instance,
            custom_emoji=self.settings.telegram_custom_emoji_verified,
            conversation_redis=conversations,
            conversation_prefix=self.policy.scope.redis.key_prefix + "conversations:",
        )
        self.application = application
        from shop_bot.port.membership import Membership

        application.dispatcher.message.outer_middleware(Membership(application, self.settings))
        application.dispatcher.callback_query.outer_middleware(
            Membership(application, self.settings)
        )
        return application

    async def work(self):
        from shop_bot.core.asyncio import run_sync
        from shop_bot.standalone.panel import rename_service
        from sunrise_infrastructure.broadcasts import BroadcastService
        from sunrise_infrastructure.operational_monitor import OperationalMonitor
        from sunrise_infrastructure.panel_contacts import PanelContactSync
        from sunrise_infrastructure.scheduler import Scheduler
        from sunrise_infrastructure.subscription_archive import DeferredArchiveOwnerNotices
        from sunrise_infrastructure.subscription_engagement import SubscriptionEngagement

        async def repeat(name, interval):
            kept = {}

            def archive_notices():
                # The owner-notice replay pages with a cursor, so it lives as long as its commerce.
                if kept.get("commerce") is not self.commerce:
                    kept["commerce"] = self.commerce
                    kept["notices"] = DeferredArchiveOwnerNotices(self.commerce, self.notifications)
                return kept["notices"].run_pending()

            def perform():
                with self.lock.read():
                    if not self.commerce:
                        return
                    scheduler = Scheduler(self.commerce, self.settings)
                    broadcasts = BroadcastService(self.commerce, self.settings)
                    groups = {
                        "payments": (self.payments.recover,),
                        "access": (
                            self.refresh_mappings,
                            # Renames first: provisioning waits on a move in progress (row 2.5).
                            lambda: rename_service(self.db, self.instance_id).run_due(),
                            self.commerce.run_jobs,
                            lambda: PanelContactSync(self.commerce).run_pending(),
                        ),
                        "events": (
                            lambda: self.events.reconcile_pending(limit=5),
                            scheduler.sync_panel_routes,
                            lambda: SubscriptionEngagement(
                                self.commerce, self.notifications
                            ).run_due(),
                            archive_notices,
                            # Stale delivery checks close first, so they never reach the alert.
                            lambda: OperationalMonitor(
                                self.db, self.settings
                            ).auto_acknowledge_deliveries(),
                            lambda: OperationalMonitor(self.db, self.settings).notify_owner(),
                        ),
                        "notifications": (
                            scheduler.notify_ready,
                            scheduler.remind,
                            broadcasts.expand_pending,
                            self.notifications.deliver_pending,
                            broadcasts.report_completed,
                        ),
                        "retention": (
                            self.commerce.retention.schedule_due,
                            self.commerce.retention.run_jobs,
                        ),
                    }
                    for operation in groups[name]:
                        try:
                            operation()
                        except Exception as error:
                            log.error(
                                "operation=customer_recovery task=%s error_type=%s",
                                name,
                                type(error).__name__,
                            )

            while True:
                try:
                    await run_sync(perform)
                except Exception as error:
                    log.error(
                        "operation=customer_recovery task=%s error_type=%s",
                        name,
                        type(error).__name__,
                    )
                await asyncio.sleep(interval)

        tasks = [
            asyncio.create_task(repeat(name, interval), name="customer-" + name)
            for name, interval in (
                ("payments", 15),
                ("access", 15),
                ("events", 60),
                ("notifications", 15),
                ("retention", 300),
            )
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def close(self):
        with self.lock.write():
            if self.panel:
                self.panel.client.close()
            if self.redis:
                self.redis.close()
            self.db.engine.dispose()
            from shop_bot.port.context import current, install

            if current() is self:
                install(None)
