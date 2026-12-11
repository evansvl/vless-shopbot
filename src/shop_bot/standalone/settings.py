"""Standalone `SettingsSource` and `SettingsEditor` over the settings of the installation.

Plan 3.3 row 2.1, 5.1, 5.4 and 6.2. Settings stay where the installation already keeps them:
`site:<key>` rows of `v5_settings` with `{"value": str}`, plus the JSON rows `discounts`,
`maintenance`, `payment_methods` and `panel_mapping`. Nothing is moved or rewritten on upgrade,
and the old screens (`/settings`, `/messages`, the Telegram admin) keep seeing the same values:

- Every field of `StandaloneSettings` has one entry in `FIELDS`. A field with an old key
  (`OLD_KEYS`) is read from it and written back to it: `site:` keys through
  `Configuration.update`, which keeps `discounts` and `maintenance` in step
  (`shop_bot/port/configuration.py`); method flags into `payment_methods`, the external squad
  into `panel_mapping`.
- A value the old storage cannot hold goes to a new row `site:<path>` (for example
  `site:shop.instructions.macos`), its value JSON in the string `{"value": "<json>"}`, so the old
  `Configuration.all()` still reads every `site:*` row. Texts with markup or placeholders, extra
  referral levels, different withdrawal minimums per method and methods the old row does not
  list are such values; whatever the old storage can hold is still written there.
- Keys the schema dropped (`REMOVED_KEYS`) are never read or written.
- Reading is soft: a stored value the schema rejects stays in storage and is reported as a
  warning with the field path; `settings` carries the default for it (`load_stored`, owner
  decision on plan 6.2). A form group with such a field saves only with the field fixed.
- Env variables named in the field hints win over stored values of the install settings and
  lock those fields in the form. `PANEL_LOGIN` and `PANEL_PASSWORD` are an exception: as before,
  they only seed the first start, then the stored login and password hash apply.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import html
import json
import logging
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from pydantic import BaseModel, SecretStr, ValidationError
from sqlalchemy import select
from werkzeug.security import generate_password_hash

from shop_bot.port.configuration import Configuration
from vless_shopbot_core.errors import SettingsInvalid
from vless_shopbot_core.models import FieldError, LoadedSettings, ShopScope
from vless_shopbot_core.settings import (
    InstallSettings,
    SettingsForm,
    ShopSettings,
    StandaloneSettings,
    apply_patch,
    describe,
    field_errors,
    leaves,
    load_stored,
)
from vless_shopbot_core.settings.meta import Leaf, leaf_map
from vless_shopbot_core.settings.validation import nest
from vless_shopbot_core.settings.validators import admin_id_items, tme_channel
from vless_shopbot_core.texts import OLD_SETTING_KEYS, html_escape
from vless_shopbot_infrastructure.db import Setting

from .context import StandaloneContext
from .jobs import temporary_errors

__all__ = [
    "BY_PATH",
    "FIELDS",
    "OLD_KEYS",
    "REMOVED_KEYS",
    "StandaloneSettingsEditor",
    "StandaloneSettingsSource",
    "make",
    "stored_install_settings",
    "store_values",
    "write_raw",
    "write_values",
]

log = logging.getLogger(__name__)

SHOP, INSTALL = "shop.", "install."
JSON_ROWS = ("payment_methods", "panel_mapping")
"""JSON rows read besides what `Configuration.all()` gives (site rows, discounts, maintenance)."""

STARS_METHOD = "telegram_stars"
OLD_STARS_RATE = "1.00"
"""Rate the old runtime used when stars were on and no rate was saved (`TelegramStarsConfig`)."""

REFERRAL_KEYS = (
    "enable_referrals",
    "referral_percentage",
    "referral_discount",
    "discount_cap",
    "bonus_cap",
)
"""Old keys `Configuration.update` folds into the `discounts` row together."""

FIRST_START_ENV = frozenset({"install.web_login.login", "install.web_login.password"})
"""Fields whose env variable only seeds the first start (plan 5.1), so it never locks them."""

_ABSENT = object()

Old = Mapping[str, str]
"""`Configuration.all()`: old keys and new paths without `site:`, all values strings."""
Rows = Mapping[str, Any]
"""The JSON rows of `JSON_ROWS` by key."""


@dataclass(frozen=True)
class RowPatch:
    """A change of a JSON row of `v5_settings`: `apply` gets its current value (None if absent)."""

    key: str
    apply: Callable[[Any], Any]


Writes = dict[str, "str | RowPatch"]
"""`site:` keys (without the prefix) with string values, and row patches under `row:<name>`."""


# --- encoding -------------------------------------------------------------------------------------


def _plain(value: Any) -> Any:
    """A python or raw value as JSON-friendly data; secrets revealed."""
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, Decimal | UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_plain(item) for item in value]
    return value


def _old_string(value: Any) -> str:
    """A value the way the old `/settings` form stored it: one string, lists joined by commas."""
    value = _plain(value)
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return ",".join(_old_string(item) for item in value)
    return str(value)


def _json(value: Any) -> str:
    return json.dumps(_plain(value), ensure_ascii=False)


def _rubles_to_kop(value: str) -> object:
    """'100' or '99.5' rubles as kopecks; anything else is returned for the schema to reject."""
    try:
        kop = Decimal(value.strip().replace(",", ".")) * 100
    except (InvalidOperation, AttributeError):
        return value
    return int(kop) if kop.is_finite() and kop == kop.to_integral_value() else value


def _kop_to_rubles(kop: int) -> str:
    return str(Decimal(kop) / 100)


def _old_text(value: str) -> str:
    """An old plain text as a Telegram HTML override: markup and braces are literal."""
    return html_escape(value).replace("{", "{{").replace("}", "}}")


def _plain_text(override: str) -> str | None:
    """The old plain text that gives exactly this override; None if it has markup or slots."""
    plain = html.unescape(override).replace("{{", "{").replace("}}", "}")
    return plain if _old_text(plain) == override else None


def _methods(rows: Rows) -> list[dict[str, Any]]:
    value = rows.get("payment_methods")
    methods = value.get("methods") if isinstance(value, Mapping) else None
    return [item for item in methods or () if isinstance(item, Mapping) and item.get("id")]


def _stars_on(rows: Rows) -> bool:
    return any(m["id"] == STARS_METHOD and m.get("enabled") is True for m in _methods(rows))


def _set_method_flags(flags: Mapping[str, bool]) -> Callable[[Any], Any]:
    """Row patch of `payment_methods`: new `enabled` flags of the listed ids, version bumped."""

    def apply(current: Any) -> Any:
        if not isinstance(current, dict) or not isinstance(current.get("methods"), list):
            return current
        value = copy.deepcopy(current)
        changed = False
        for method in value["methods"]:
            if isinstance(method, dict) and method.get("id") in flags:
                enabled = bool(flags[method["id"]])
                changed = changed or method.get("enabled") is not enabled
                method["enabled"] = enabled
        if changed:  # as the runtime does on every change of the row
            version = value.get("version")
            value["version"] = (version if type(version) is int else 1) + 1
        return value

    return apply


def _decoded(old: Old, path: str) -> object:
    """A new row's value: JSON in the stored string; a broken one is left for the schema."""
    if path not in old:
        return _ABSENT
    try:
        return json.loads(old[path])
    except ValueError:
        return old[path]


# --- fields ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Field:
    """Where one leaf of `StandaloneSettings` is stored and how it is converted.

    `old`: the old `site:` key it is read from and written to; None for a new row `site:<path>`.
    `fallback`: for a new row, the schema input from old storage while the row is absent or null.
    `also`: extra old keys a write keeps in step, as {key: value to string}.
    """

    path: str
    old: str | None = None
    fallback: Callable[[Old, Rows], object] | None = None
    also: Mapping[str, Callable[[Any], str]] | None = None

    def load(self, old: Old, rows: Rows) -> object:
        """The stored schema input of the field, or `_ABSENT` for the schema default."""
        if self.old is not None:
            return old.get(self.old, _ABSENT)
        value = _decoded(old, self.path)
        if self.fallback is not None and (value is _ABSENT or value is None):
            return self.fallback(old, rows)
        return value

    def dump(self, value: Any, old: Old, rows: Rows) -> Writes:
        """What to store for `value`, given the current storage."""
        stored: Writes = {self.old: _old_string(value)} if self.old else {self.path: _json(value)}
        for key, convert in (self.also or {}).items():
            stored[key] = convert(value)
        return stored


class TrialField(Field):
    """`shop.trial.days` from `trial_enabled` and `trial_duration_days` (plan 5.1, 10.2 п. 5)."""

    def load(self, old: Old, rows: Rows) -> object:
        if old.get("trial_enabled") == "false":
            return 0
        return old.get("trial_duration_days", _ABSENT)

    def dump(self, value: Any, old: Old, rows: Rows) -> Writes:
        """0 switches the trial off and keeps the old duration, which had to be above 0."""
        if _plain(value) in (0, "0"):
            return {"trial_enabled": "false"}
        return {"trial_enabled": "true", "trial_duration_days": _old_string(value)}


class StarsRateField(Field):
    """The old runtime sold stars at 1.00 ₽ when no rate was saved; that rate carries over."""

    def load(self, old: Old, rows: Rows) -> object:
        if self.old in old:
            return old[self.old]
        return OLD_STARS_RATE if _stars_on(rows) else _ABSENT


class StarsEnabledField(Field):
    """The `telegram_stars` flag of `payment_methods`; a new row when the old row lacks it."""

    def load(self, old: Old, rows: Rows) -> object:
        listed = [m for m in _methods(rows) if m["id"] == STARS_METHOD]
        if listed:
            return listed[0].get("enabled") is True
        return _decoded(old, self.path)

    def dump(self, value: Any, old: Old, rows: Rows) -> Writes:
        if any(m["id"] == STARS_METHOD for m in _methods(rows)):
            flags = {STARS_METHOD: _plain(value) is True}
            patch = RowPatch("payment_methods", _set_method_flags(flags))
            return {"row:payment_methods.stars": patch}
        return {self.path: _json(value)}


class MethodsField(Field):
    """Flags of `payment_methods` without stars; methods the old row lacks go to a new row."""

    def load(self, old: Old, rows: Rows) -> object:
        extra = _decoded(old, self.path)
        listed = {m["id"]: m.get("enabled") is True for m in _methods(rows)}
        listed.pop(STARS_METHOD, None)
        if extra is _ABSENT and not listed:
            return _ABSENT
        if not isinstance(extra, Mapping):
            return extra if extra is not _ABSENT else listed  # a broken row is reported
        return {**extra, **listed}

    def dump(self, value: Any, old: Old, rows: Rows) -> Writes:
        methods = _plain(value)
        if not isinstance(methods, Mapping):
            return {self.path: _json(methods)}
        listed = {m["id"] for m in _methods(rows)} - {STARS_METHOD}
        stored: Writes = {self.path: _json({k: v for k, v in methods.items() if k not in listed})}
        flags = {k: v for k, v in methods.items() if k in listed}
        if flags:
            stored["row:payment_methods.methods"] = RowPatch(
                "payment_methods", _set_method_flags(flags)
            )
        return stored


class MinPaymentField(Field):
    """`minimum_subscription_amount` (rubles) of `payment_methods`; a new row without the row."""

    def load(self, old: Old, rows: Rows) -> object:
        value = rows.get("payment_methods")
        if isinstance(value, Mapping) and "minimum_subscription_amount" in value:
            return _rubles_to_kop(str(value["minimum_subscription_amount"]))
        return _decoded(old, self.path)

    def dump(self, value: Any, old: Old, rows: Rows) -> Writes:
        listed = rows.get("payment_methods")
        if not isinstance(listed, Mapping) or "minimum_subscription_amount" not in listed:
            return {self.path: _json(value)}
        try:
            amount = _kop_to_rubles(int(_plain(value)))
        except (TypeError, ValueError):
            return {self.path: _json(value)}  # unchecked raw write that the row cannot hold

        def apply(current: Any) -> Any:
            if not isinstance(current, dict) or "minimum_subscription_amount" not in current:
                return current
            if current["minimum_subscription_amount"] == amount:
                return current
            version = current.get("version")
            version = (version if type(version) is int else 1) + 1
            return {**current, "minimum_subscription_amount": amount, "version": version}

        return {"row:payment_methods.minimum": RowPatch("payment_methods", apply)}


class SquadField(Field):
    """`external_squad_uuid` of the `panel_mapping` row the Telegram admin edits."""

    def load(self, old: Old, rows: Rows) -> object:
        mapping = rows.get("panel_mapping")
        if not isinstance(mapping, Mapping) or "external_squad_uuid" not in mapping:
            return _ABSENT
        return mapping["external_squad_uuid"]

    def dump(self, value: Any, old: Old, rows: Rows) -> Writes:
        squad = _plain(value) or None

        def apply(current: Any) -> Any:
            mapping = dict(current) if isinstance(current, dict) else {"project_prefix": ""}
            mapping["external_squad_uuid"] = squad
            return mapping

        return {"row:panel_mapping": RowPatch("panel_mapping", apply)}


class TextsField(Field):
    """Overrides: plain ones in the old text keys of `/messages`, the rest in a new row."""

    def load(self, old: Old, rows: Rows) -> object:
        overrides: dict[str, Any] = {
            key: _old_text(old[name])
            for name, key in OLD_SETTING_KEYS.items()
            if old.get(name, "").strip()  # an empty old text means the standard one
        }
        extra = _decoded(old, self.path)
        if not isinstance(extra, Mapping):
            return extra if extra is not _ABSENT else overrides or _ABSENT
        # Moving a text into the new row clears its old key, so a non-empty old key is a later
        # edit in /messages and wins.
        return {**extra, **overrides}

    def dump(self, value: Any, old: Old, rows: Rows) -> Writes:
        overrides = _plain(value)
        if not isinstance(overrides, Mapping):
            return {self.path: _json(overrides)}
        extra = dict(overrides)
        stored: Writes = {}
        for name, key in OLD_SETTING_KEYS.items():
            text = overrides.get(key)
            plain = _plain_text(text) if isinstance(text, str) else None
            if plain is not None:
                stored[name] = plain
                extra.pop(key)
            elif name in old:
                stored[name] = ""  # standard text, or the override in the new row
        stored[self.path] = _json(extra)
        return stored


class PasswordField(Field):
    """`install.web_login.password` is write only: a save stores the hash as before."""

    def load(self, old: Old, rows: Rows) -> object:
        return _ABSENT

    def dump(self, value: Any, old: Old, rows: Rows) -> Writes:
        raw = _plain(value)
        return {"panel_password_hash": generate_password_hash(raw)} if raw else {}


def _levels_fallback(old: Old, rows: Rows) -> object:
    return [old["referral_percentage"]] if "referral_percentage" in old else _ABSENT


def _first_level(value: Any) -> str:
    levels = _plain(value)
    if isinstance(levels, str):
        levels = levels.replace(";", ",").split(",")
    return _old_string(levels[0] if isinstance(levels, list) and levels else levels).strip()


def _min_kop_fallback(old: Old, rows: Rows) -> object:
    return _rubles_to_kop(old["minimum_withdrawal"]) if "minimum_withdrawal" in old else _ABSENT


def _old(path: str, key: str) -> Field:
    return Field(path, key)


def _new(path: str, fallback: Callable[[Old, Rows], object] | None = None, **kw: Any) -> Field:
    return Field(path, None, fallback=fallback, **kw)


_MIN_KOP = "shop.referrals.withdrawal.min_kop."
PAYOUT_METHODS = ("sbp", "card", "usdt_trc20", "ton")

FIELDS: tuple[Field, ...] = (
    _old("shop.brand.name", "service_name"),
    _old("shop.support.extra_contact", "support_user"),
    _old("shop.channel.url", "channel_url"),
    _old("shop.channel.required", "force_subscription"),
    _old("shop.instructions.android", "android_url"),
    _old("shop.instructions.ios", "ios_url"),
    _old("shop.instructions.windows", "windows_url"),
    _new("shop.instructions.macos"),
    _old("shop.instructions.linux", "linux_url"),
    TrialField("shop.trial.days", "trial_duration_days"),
    MethodsField("shop.payments.methods"),
    StarsEnabledField("shop.payments.stars_enabled"),
    StarsRateField("shop.payments.stars_rate", "telegram_stars_rub_per_star"),
    _new("shop.payments.ask_receipt_email"),
    MinPaymentField("shop.payments.min_payment_kop"),
    _new("shop.reminders.hours_before"),
    _old("shop.referrals.enabled", "enable_referrals"),
    _new("shop.referrals.levels", _levels_fallback, also={"referral_percentage": _first_level}),
    _old("shop.referrals.welcome_percent", "referral_discount"),
    _old("shop.referrals.cap", "discount_cap"),
    _old("shop.referrals.bonus_cap", "bonus_cap"),
    _new("shop.referrals.withdrawal.enabled"),
    _new("shop.referrals.withdrawal.methods"),
    *(_new(_MIN_KOP + method, _min_kop_fallback) for method in PAYOUT_METHODS),
    _new("shop.balance.enabled"),
    _new("shop.menu.show_expiry"),
    _new("shop.documents.refund_hours"),
    _new("shop.documents.clients"),
    TextsField("shop.texts.overrides"),
    _old("shop.appearance.custom_emoji", "telegram_custom_emoji"),
    _new("shop.appearance.timezone"),
    _new("install.telegram.bot_code"),
    _old("install.telegram.token", "telegram_bot_token"),
    _old("install.telegram.admin_ids", "admin_telegram_id"),
    _new("install.telegram.updates"),
    _old("install.panel.url", "remnawave_base_url"),
    _old("install.panel.token", "remnawave_api_token"),
    _old("install.panel.webhook_secret", "remnawave_webhook_secret"),
    _old("install.panel.subscription_hosts", "remnawave_subscription_hosts"),
    _old("install.panel.node_uuids", "remnawave_node_uuids"),
    SquadField("install.panel.external_squad"),
    _old("install.merchant.platega.merchant_id", "platega_merchant_id"),
    _old("install.merchant.platega.secret", "platega_secret"),
    _old("install.merchant.cryptobot.token", "cryptobot_token"),
    _old("install.merchant.cryptobot.environment", "cryptobot_environment"),
    _old("install.merchant.heleket.merchant_id", "heleket_merchant_id"),
    _old("install.merchant.heleket.api_key", "heleket_api_key"),
    _old("install.support_bot.token", "support_bot_token"),
    _old("install.support_bot.group_id", "support_group_id"),
    _old("install.web_login.login", "panel_login"),
    PasswordField("install.web_login.password", "panel_password_hash"),
    _old("install.maintenance", "maintenance_enabled"),
)
BY_PATH: Mapping[str, Field] = {field.path: field for field in FIELDS}

OLD_KEYS: Mapping[str, str] = {
    **{field.old: field.path for field in FIELDS if field.old},
    "trial_enabled": "shop.trial.days",
    "referral_percentage": "shop.referrals.levels",
    "minimum_withdrawal": _MIN_KOP + "*",
    "payment_methods": (
        "shop.payments.methods, shop.payments.stars_enabled, shop.payments.min_payment_kop"
    ),
    "panel_mapping": "install.panel.external_squad",
    **{name: f"shop.texts.overrides[{key}]" for name, key in OLD_SETTING_KEYS.items()},
}
"""Old key (a `site:` key or a JSON row) and the field it lands in (plan 5.1)."""

REMOVED_KEYS = frozenset(
    {
        "telegram_bot_username",  # taken from getMe
        "domain",
        "terms_url",
        "privacy_url",
        "terms_version",
        "privacy_version",
        "panel_password",  # the plain first-start password, replaced by the hash
        "platega_base_url",
    }
)
"""Old `site:` keys that are no longer read; they stay in the database untouched (plan 6.2)."""


def _check_fields() -> None:
    paths = {leaf.path for leaf in leaves(StandaloneSettings)}
    if paths != set(BY_PATH):
        raise RuntimeError(f"settings map out of step with the schema: {paths ^ set(BY_PATH)}")


_check_fields()


# --- storage --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    """What the stored settings are made of: old view of `site:` rows and the JSON rows."""

    old: dict[str, str]
    rows: dict[str, Any]

    def raw(self, prefix: str) -> dict[str, Any]:
        """Stored schema input of every field under `prefix`, dotted paths without the prefix."""
        values = {}
        for field in FIELDS:
            if field.path.startswith(prefix):
                value = field.load(self.old, self.rows)
                if value is not _ABSENT:
                    values[field.path.removeprefix(prefix)] = value
        return values

    def dump(self, path: str, value: Any) -> Writes:
        return BY_PATH[path].dump(value, self.old, self.rows)

    def revision(self) -> str:
        data = json.dumps([self.old, self.rows], sort_keys=True, default=str).encode()
        return hashlib.sha256(data).hexdigest()[:32]


def _snapshot(ctx: StandaloneContext) -> Snapshot:
    with ctx.transaction() as session:
        return _snapshot_in(session, ctx.db)


def _snapshot_in(session: Any, db: Any) -> Snapshot:
    old = Configuration(db).all()
    rows = {}
    for key in JSON_ROWS:
        row = session.get(Setting, key)
        if row is not None:
            rows[key] = row.value
    return Snapshot(old, rows)


def stored_shop_settings(db: Any) -> ShopSettings:
    """The shop settings as stored, read synchronously from a `Database`.

    For code that runs outside the ports without a context: the old payment transport credits
    a paid topup, and the engine pays referral rewards of an order, by these settings (row 2.6).
    Inside a transaction of `db` it reads in that transaction.
    """
    from vless_shopbot_infrastructure.db import active_transaction

    current = active_transaction.get()
    if current is not None and current[0] is db:
        return load_stored(_snapshot_in(current[1], db).raw(SHOP)).settings
    with db.transaction() as session:
        return load_stored(_snapshot_in(session, db).raw(SHOP)).settings


def live_channel(db: Any) -> Callable[[], Awaitable[str | None]]:
    """`@name` of the shop's channel as stored now, by the core's rule (`tme_channel`).

    The session guard asks it before each `getChatMember`, so a channel changed in the settings
    is checked without a restart, and the guard and the gate never disagree (row 3.7). The
    settings are parsed once per revision; a database outage is a `TemporaryFailure`, so the
    update is repeated rather than shown as an error.
    """
    cached: dict[str, Any] = {}

    def read() -> str | None:
        with db.transaction() as session:
            snapshot = _snapshot_in(session, db)
        revision = snapshot.revision()
        if cached.get("revision") != revision:
            url = load_stored(snapshot.raw(SHOP)).settings.channel.url
            name = tme_channel(str(url)) if url else None
            cached.update(revision=revision, name=f"@{name}" if name else None)
        return cached["name"]

    async def channel() -> str | None:
        with temporary_errors():
            return await asyncio.to_thread(read)

    return channel


def current_admin_ids(db: Any, env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """`install.telegram.admin_ids` read now, synchronously (row 3.7).

    `ADMIN_TELEGRAM_ID` wins over the stored value; `env` defaults to `process_env()`, the
    process environment over `.env`, the source the owner snapshot is read from. Items are
    checked one by one (`admin_id_items`): a bad item is dropped with a warning that names no
    value, the valid ones stay, as in the old bot. The old bot's checks (`telegram_admin_ids`,
    `authorize_admin`) and the core bot's `IsAdmin` read this, so a removed ID loses access on
    its next update.
    """
    from shop_bot.core.config import process_env
    from vless_shopbot_infrastructure.db import active_transaction

    env = process_env() if env is None else env
    override = (env.get("ADMIN_TELEGRAM_ID") or "").strip()
    if override:
        value: object = override
    else:
        current = active_transaction.get()
        if current is not None and current[0] is db:
            snapshot = _snapshot_in(current[1], db)
        else:
            with db.transaction() as session:
                snapshot = _snapshot_in(session, db)
        value = snapshot.raw(INSTALL).get("telegram.admin_ids")
    valid, bad = admin_id_items(value)
    if bad:
        log.warning("operation=admin_ids result=dropped count=%d", bad)
    return tuple(str(item) for item in valid)


def stored_install_settings(ctx: StandaloneContext) -> InstallSettings:
    """The install settings with env overrides, read synchronously (row 2.5 background work)."""
    with ctx.transaction() as session:
        snapshot = _snapshot_in(session, ctx.db)
    return _install_state(ctx.env, snapshot)[0]


def _referral_defaults() -> dict[str, str]:
    """What the source reads for an absent referral key: the schema default."""
    referrals = ShopSettings().referrals
    return {
        "enable_referrals": _old_string(referrals.enabled),
        "referral_percentage": _old_string(referrals.levels[0]),
        "referral_discount": _old_string(referrals.welcome_percent),
        "discount_cap": _old_string(referrals.cap),
        "bonus_cap": _old_string(referrals.bonus_cap),
    }


def store_values(ctx: StandaloneContext, values: Mapping[str, str | RowPatch]) -> None:
    """Writes `site:` values through `Configuration.update` and row patches, in one transaction.

    `Configuration.update` rebuilds the `discounts` row from the `site:` referral keys, which
    can be stale (the old runtime read `discounts`); so a write of any referral key also writes
    the others with their current values, the ones `Configuration.all()` gives.
    """
    if not values:
        return
    site = {key: value for key, value in values.items() if isinstance(value, str)}
    patches = [value for value in values.values() if isinstance(value, RowPatch)]
    with ctx.transaction() as session:
        configuration = Configuration(ctx.db)
        if set(REFERRAL_KEYS) & set(site):
            current = _referral_defaults() | {
                key: value for key, value in configuration.all().items() if key in REFERRAL_KEYS
            }
            site = {**current, **site}
            row = session.scalar(
                select(Setting).where(Setting.key == "discounts").with_for_update()
            )
            if row is None:  # `Configuration.update` expects the row
                default = {"cap": "100", "bonus_cap": "100", "secondary": []}
                session.add(Setting(key="discounts", value=default))
                session.flush()
        if site:
            configuration.update(site)
        for patch in patches:
            row = session.scalar(select(Setting).where(Setting.key == patch.key).with_for_update())
            current = copy.deepcopy(row.value) if row is not None else None
            value = patch.apply(current)
            if value is None or value == current:
                continue
            if row is None:
                session.add(Setting(key=patch.key, value=value))
            else:
                row.value = value
            session.flush()


def write_values(ctx: StandaloneContext, values: Mapping[str, object]) -> None:
    """Stores values of `shop.*` and `install.*` paths where the fields live, unchecked."""
    with ctx.transaction():
        snapshot = _snapshot(ctx)
        writes: Writes = {}
        for path, value in values.items():
            writes.update(snapshot.dump(path, value))
        store_values(ctx, writes)


def write_raw(ctx: StandaloneContext, path: str, value: object) -> None:
    """Stores the value of one `shop.*` or `install.*` path where the field lives, unchecked."""
    write_values(ctx, {path: value})


# --- install settings -----------------------------------------------------------------------------


def _drop(data: dict[str, Any], loc: tuple[str, ...]) -> bool:
    node: Any = data
    for part in loc[:-1]:
        node = node.get(part) if isinstance(node, dict) else None
    if isinstance(node, dict) and loc and loc[-1] in node:
        del node[loc[-1]]
        return True
    return False


def _load_install(raw: Mapping[str, Any]) -> tuple[InstallSettings, tuple[FieldError, ...]]:
    """Install settings with a default and a warning for each value the schema rejects."""
    data = nest(dict(raw))
    warnings: list[FieldError] = []
    for _ in range(10):
        try:
            return InstallSettings.model_validate(data), tuple(dict.fromkeys(warnings))
        except ValidationError as exc:
            warnings.extend(field_errors(exc, "install"))
            dropped = False
            for error in exc.errors(include_input=False, include_url=False):
                loc = tuple(str(part) for part in error["loc"] if not str(part).startswith("["))
                reset = (error.get("ctx") or {}).get("reset")
                if isinstance(reset, str):
                    loc = (*loc, reset)
                # The innermost stored key on the error path: a list item drops the whole list.
                while loc and not _drop(data, loc):
                    loc = loc[:-1]
                dropped = dropped or bool(loc)
            if not dropped:
                break
    warnings.append(
        FieldError("install", "reset", "Настройки не прочитаны, действуют стандартные.")
    )
    return InstallSettings(), tuple(dict.fromkeys(warnings))


def _install_state(
    env: Mapping[str, str], snapshot: Snapshot
) -> tuple[InstallSettings, tuple[FieldError, ...], dict[str, str]]:
    """Install settings, warnings with `install.*` paths and the env-locked paths.

    A value from env that the schema rejects gets its own warning that points to .env.
    """
    locked = _env_overrides(env)
    settings, warnings = _load_install(snapshot.raw(INSTALL) | locked)
    known = leaf_map(InstallSettings)
    result = []
    for warning in warnings:
        leaf = _leaf_of(warning.path.removeprefix(INSTALL), known)
        if leaf is not None and leaf.path in locked:
            warning = FieldError(
                warning.path,
                "env_invalid",
                f"Значение из .env ({leaf.ui.env}) не проходит проверку: {warning.message} "
                "Исправьте его в .env и перезапустите бота.",
            )
        result.append(warning)
    return settings, tuple(dict.fromkeys(result)), locked


def _env_overrides(env: Mapping[str, str]) -> dict[str, str]:
    """`install.*` paths set in env, as {path without `install.`: value}."""
    values = {}
    for leaf in leaves(InstallSettings):
        name = leaf.ui.env
        if name and INSTALL + leaf.path not in FIRST_START_ENV and (env.get(name) or "").strip():
            values[leaf.path] = env[name].strip()
    return values


# --- saving ---------------------------------------------------------------------------------------


def _leaf_of(path: str, known: Mapping[str, Leaf]) -> Leaf | None:
    """The leaf a warning path belongs to: `texts.overrides.about` is `texts.overrides`."""
    parts = path.split(".")
    for size in range(len(parts), 0, -1):
        leaf = known.get(".".join(parts[:size]))
        if leaf is not None:
            return leaf
    return None


def _unfixed(
    model: type[BaseModel],
    warnings: Iterable[FieldError],
    patch: Mapping[str, object],
    locked: Collection[str] = (),
) -> list[FieldError]:
    """Plan 6.2: a group saves only when its fields with a stored invalid value are in the patch.

    A field set in env is not stored here and cannot be fixed in the form, so it never blocks.
    """
    known = leaf_map(model)
    groups = {known[path].ui.group for path in patch if path in known}
    errors = []
    for warning in warnings:
        leaf = _leaf_of(warning.path, known)
        if leaf is None or leaf.path in locked:
            continue
        if leaf.ui.group in groups and leaf.path not in patch:
            errors.append(
                FieldError(
                    warning.path,
                    "stored_invalid",
                    "Сохранённое значение не проходит проверку. Исправьте его, "
                    "чтобы сохранить эту группу.",
                )
            )
    return errors


def _withdrawal_minimums(settings: ShopSettings) -> Writes:
    """Equal minimums go to the old `minimum_withdrawal` (rows null); different ones to rows."""
    minimums = settings.referrals.withdrawal.min_kop
    values = {getattr(minimums, method) for method in PAYOUT_METHODS}
    if len(values) == 1:
        (kop,) = values
        rows: Writes = {_MIN_KOP + method: "null" for method in PAYOUT_METHODS}
        return {"minimum_withdrawal": _kop_to_rubles(kop), **rows}
    return {_MIN_KOP + method: _json(getattr(minimums, method)) for method in PAYOUT_METHODS}


def _save(ctx: StandaloneContext, patch: Mapping[str, object], actor: str) -> ShopSettings:
    with ctx.transaction():
        snapshot = _snapshot(ctx)
        loaded = load_stored(snapshot.raw(SHOP))
        install, install_warnings, locked = _install_state(ctx.env, snapshot)
        shop_patch = {k: v for k, v in patch.items() if not k.startswith(INSTALL)}
        install_patch = {
            k.removeprefix(INSTALL): v for k, v in patch.items() if k.startswith(INSTALL)
        }
        errors = _unfixed(ShopSettings, loaded.warnings, shop_patch)
        install_unfixed = _unfixed(
            InstallSettings,
            [replace(w, path=w.path.removeprefix(INSTALL)) for w in install_warnings],
            install_patch,
            locked,
        )
        errors += [replace(e, path=INSTALL + e.path) for e in install_unfixed]
        new_shop = new_install = None
        try:
            new_shop = apply_patch(ShopSettings, loaded.settings, shop_patch)
        except SettingsInvalid as error:
            errors.extend(error.errors)
        try:
            new_install = apply_patch(InstallSettings, install, install_patch, locked=locked)
        except SettingsInvalid as error:
            errors.extend(replace(e, path=INSTALL + e.path) for e in error.errors)
        if errors:
            raise SettingsInvalid(tuple(dict.fromkeys(errors)))
        assert new_shop is not None and new_install is not None
        writes: Writes = {}
        changed: list[str] = []
        for prefix, before, after, sent, skip in (
            (SHOP, loaded.settings, new_shop, shop_patch, {}),
            (INSTALL, install, new_install, install_patch, locked),
        ):
            old_data, new_data = before.model_dump(), after.model_dump()
            for leaf in leaves(type(after)):
                value = _get(new_data, leaf.path)
                if leaf.path in skip or (leaf.secret and _plain(value) is None):
                    continue  # set in env, or an empty secret that keeps the saved one
                if leaf.path.startswith("referrals.withdrawal.min_kop."):
                    continue  # all four together below
                if leaf.path in sent or _plain(value) != _plain(_get(old_data, leaf.path)):
                    writes.update(snapshot.dump(prefix + leaf.path, value))
                    changed.append(prefix + leaf.path)
        minimums = loaded.settings.referrals.withdrawal.min_kop
        if minimums != new_shop.referrals.withdrawal.min_kop or any(
            path.startswith("referrals.withdrawal.min_kop.") for path in shop_patch
        ):
            writes.update(_withdrawal_minimums(new_shop))
            changed.append(_MIN_KOP + "*")
        store_values(ctx, writes)
    log.info("operation=settings_save actor=%s fields=%s", actor, ",".join(changed) or "-")
    return new_shop


# --- ports ----------------------------------------------------------------------------------------


class _Settings:
    """Shared by the source and the editor of one installation."""

    def __init__(self, ctx: StandaloneContext):
        self.ctx = ctx

    def check(self, s: ShopScope) -> None:
        if s.shop_id != self.ctx.scope.shop_id:
            raise LookupError(f"shop {s.shop_id} is not served by this installation")

    async def snapshot(self) -> Snapshot:
        """Stored values of the shop and the installation; a database outage is temporary."""
        with temporary_errors():
            return await self.ctx.run(_snapshot, self.ctx)

    def shop(self, snapshot: Snapshot) -> LoadedSettings:
        """Warnings are not logged: settings load on every update, the form shows them."""
        return load_stored(snapshot.raw(SHOP))

    def install(self, snapshot: Snapshot) -> tuple[InstallSettings, tuple[FieldError, ...], dict]:
        return _install_state(self.ctx.env, snapshot)


class StandaloneSettingsSource:
    """`SettingsSource` of the installation; `install()` gives the standalone-only settings."""

    def __init__(self, store: _Settings):
        self._store = store

    def __repr__(self) -> str:
        return "<StandaloneSettingsSource>"

    async def load(self, s: ShopScope) -> LoadedSettings:
        self._store.check(s)
        return self._store.shop(await self._store.snapshot())

    async def revision(self, s: ShopScope) -> str:
        self._store.check(s)
        return (await self._store.snapshot()).revision()

    async def install(self) -> tuple[InstallSettings, tuple[FieldError, ...]]:
        """Bot, panel, merchant keys, support bot, web login and maintenance (plan 5.2).

        Env variables win over stored values. Warnings have `install.*` paths.
        """
        settings, warnings, _ = self._store.install(await self._store.snapshot())
        return settings, warnings


class StandaloneSettingsEditor:
    """`SettingsEditor` of the settings screen (plan 5.4): shop paths as in `ShopSettings`,
    install paths prefixed with `install.`."""

    def __init__(self, store: _Settings):
        self._store = store

    def __repr__(self) -> str:
        return "<StandaloneSettingsEditor>"

    async def form(self) -> SettingsForm:
        snapshot = await self._store.snapshot()
        shop = self._store.shop(snapshot)
        install, install_warnings, locked = self._store.install(snapshot)
        shop_form = describe(ShopSettings, shop.settings, mode="standalone", errors=shop.warnings)
        install_form = describe(
            InstallSettings,
            install,
            mode="standalone",
            locked=tuple(locked),
            errors=[replace(e, path=e.path.removeprefix(INSTALL)) for e in install_warnings],
        )
        install_groups = tuple(
            replace(
                group,
                fields=tuple(
                    replace(
                        field,
                        path=INSTALL + field.path,
                        errors=tuple(replace(e, path=INSTALL + e.path) for e in field.errors),
                    )
                    for field in group.fields
                ),
            )
            for group in install_form.groups
        )
        return SettingsForm(
            shop_form.groups + install_groups, tuple(shop.warnings) + tuple(install_warnings)
        )

    async def save(self, patch: Mapping[str, object], actor: str) -> ShopSettings:
        return await self._store.ctx.run(_save, self._store.ctx, patch, actor)


def _get(data: Mapping[str, Any], path: str) -> Any:
    node: Any = data
    for part in path.split("."):
        node = node.get(part) if isinstance(node, Mapping) else None
    return node


def make(ctx: StandaloneContext) -> tuple[StandaloneSettingsSource, StandaloneSettingsEditor]:
    store = _Settings(ctx)
    return StandaloneSettingsSource(store), StandaloneSettingsEditor(store)
