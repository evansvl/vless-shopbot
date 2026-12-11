"""Compose the customer runtime from the existing website's validated settings."""

from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import model_validator
from sqlalchemy.engine import make_url

from shop_bot.core.config import get_settings
from shop_bot.db.settings import get_setting
from shop_bot.port.stores import StoreSettings
from vless_shopbot_core.errors import DomainError
from vless_shopbot_core.settings.validators import admin_id_items, tme_channel
from vless_shopbot_infrastructure.settings import PRODUCTION_CAPABILITIES
from vless_shopbot_infrastructure.settings import Settings as CustomerSettings


class RuntimeSettings(CustomerSettings):
    """Production uses application-owned configuration, never synthetic test admission."""

    application_instance: str
    subscription_channel: str | None = None
    subscription_channel_url: str | None = None
    force_channel: bool = False

    def current_admin_ids(self):
        """The admin list read now, `.env` and env included (row 3.7).

        Without a bound database nobody is an admin: never the snapshot of the start.
        """
        from shop_bot.port.context import current
        from shop_bot.standalone.settings import current_admin_ids

        database = getattr(getattr(self, "_runtime_policy", None), "_database", None)
        if database is None and (runtime := current()) is not None:
            database = runtime.db
        return current_admin_ids(database) if database is not None else ()

    @model_validator(mode="after")
    def safe_environment(self):
        database = make_url(self.database_url)
        if (
            self.runtime_mode != "production"
            or self.local_test
            or database.get_backend_name() != "postgresql"
            or not database.username
            or database.username == "postgres"
            or not database.database
            or len(self.secret_key) < 32
        ):
            raise ValueError(
                "Customer runtime requires a dedicated PostgreSQL application database"
            )
        UUID(self.application_instance)
        if any(
            getattr(self, name)
            for name in type(self).model_fields
            if name.endswith("_test_authorized")
        ):
            raise ValueError("Test permissions cannot be enabled in the customer runtime")
        for value in (self.dashboard_url, self.panel_base_url, self.webhook_base_url):
            if value:
                parsed = urlsplit(value)
                if (
                    parsed.scheme != "https"
                    or not parsed.hostname
                    or parsed.username
                    or parsed.password
                ):
                    raise ValueError("Public endpoints must use HTTPS without credentials")
        return self


class ApplicationPolicy:
    """Authority is the configured instance and shared database, with service ownership checks."""

    production = True
    scoped_payments = False
    payment_environment = "live"
    legacy_promos = False

    def __init__(self, settings, database, *, squads=(), subscription_hosts=(), nodes=()):
        self.config, self._database = settings, database
        self.scope = SimpleNamespace(
            scope_id=settings.application_instance,
            bot_id=settings.bot_token.split(":", 1)[0],
            redis=SimpleNamespace(key_prefix="shopbot:" + settings.application_instance + ":"),
            panel=SimpleNamespace(
                origin=settings.panel_base_url,
                contract="3.4_id",
                internal_squads=list(squads),
                external_squads=[],
                subscription_hosts=list(subscription_hosts),
                node_uuids=list(nodes),
            ),
            payment_checkout_hosts=settings.payment_checkout_hosts,
        )

    def require(self, capability=None):
        if capability is not None and (
            capability not in PRODUCTION_CAPABILITIES
            or capability
            in {"existing_recurring_status", "existing_recurring_cancel", "push_delivery"}
            or capability in {"auth_mail", "notice_email"}
            and not self.config.smtp_host
        ):
            raise DomainError("production_stage_denied", "Операция временно недоступна.", 503)

    def require_current(self, session, capability=None):
        bind = session.get_bind()
        if getattr(bind, "engine", bind) is not self._database.engine:
            raise DomainError("production_admission_denied", "Неверное хранилище приложения.", 503)
        self.require(capability)


class StartupSettingsError(ValueError):
    """A setting the bot cannot start with; the message names the setting, never its value."""


def startup_reason(error: BaseException) -> str:
    """What a log may say about a failed start: the fixed message of `StartupSettingsError`."""
    return str(error) if isinstance(error, StartupSettingsError) else "-"


def website_settings(instance_id, stores=None):
    core, stores = get_settings(), stores or StoreSettings()
    valid, bad = admin_id_items(get_setting("admin_telegram_id") or "")
    admins = [str(value) for value in valid]
    token = get_setting("telegram_bot_token") or ""
    if bad:
        # The rule of the settings screen (row 3.7); the value itself is not logged.
        raise StartupSettingsError(
            "Invalid Telegram administrator IDs (ADMIN_TELEGRAM_ID or the website setting): "
            "use positive numeric IDs separated by commas"
        )
    if not admins or not token:
        raise StartupSettingsError("Configure Telegram token and administrator IDs in the website")
    username = (get_setting("telegram_bot_username") or "").lstrip("@")
    channel = get_setting("channel_url") or ""
    # The same rule as the core's channel gate and the session guard (row 3.7).
    channel_name = tme_channel(channel) or ""
    return RuntimeSettings(
        _env_file=None,
        application_instance=instance_id,
        subscription_channel="@" + channel_name if channel_name else None,
        subscription_channel_url=channel or None,
        force_channel=get_setting("force_subscription") == "true" and bool(channel),
        runtime_mode="production",
        instance_config_path=None,
        app_name=get_setting("service_name") or "VLESS Shop Bot",
        app_slug="vless-shopbot",
        telegram_bot_username=username or None,
        telegram_custom_emoji_verified=(get_setting("telegram_custom_emoji") or "true").lower()
        in {"true", "1"},
        database_url=stores.postgres_url().render_as_string(hide_password=False),
        redis_url=stores.redis_url(),
        secret_key=core.session_secret.get_secret_value(),
        bot_token=token,
        owner_id=admins[0],
        admin_telegram_allowlist=admins,
        webhook_base_url=core.application_url.rstrip("/"),
        dashboard_url=(
            core.application_url.rstrip("/") + "/cabinet"
            if urlsplit(core.application_url).scheme == "https"
            else None
        ),
        telegram_miniapp_enabled=urlsplit(core.application_url).scheme == "https",
        support_url=get_setting("support_user") or None,
        panel_base_url=(get_setting("remnawave_base_url") or "").rstrip("/"),
        panel_token=get_setting("remnawave_api_token") or None,
        panel_webhook_secret=get_setting("remnawave_webhook_secret") or None,
        panel_contract="3.4_id",
        panel_username_prefix="shop_",
        cookie_secure=core.cookie_secure,
        mail_dir=str(core.database_path.parent / "mail"),
        # Broadcast media survive a restart: `/app/data` is the volume of the Docker image.
        media_dir=str(core.database_path.parent.resolve() / "broadcast-media"),
    )
