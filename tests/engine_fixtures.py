"""Engine test databases: the fixtures the moved engine tests share (row 3.8).

Moved from tests/port_reference/test_shared_backend.py in row 3.8, before the old bot's tests
were deleted. `isolated_database` gives a fresh PostgreSQL database cloned from a
template when SHOPBOT_TEST_POSTGRES_URL names a shopbot_test_* database, otherwise SQLite in
tmp_path with no-op stand-ins for the PostgreSQL lock and hash functions, split_part and UTC
read-back. `SEED` is shipap's config/bootstrap.example.json inlined. `SyntheticSettings` reads no
environment or .env.
"""

from __future__ import annotations

import hashlib
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from uuid import uuid4

import postgres_fixtures
import pytest
from sqlalchemy import BigInteger, event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.compiler import compiles

from vless_shopbot_infrastructure.commerce import bootstrap
from vless_shopbot_infrastructure.db import Base, Database
from vless_shopbot_infrastructure.settings import Settings

# shipap config/bootstrap.example.json, inlined: our load_bootstrap_seed() default path does not
# resolve inside this repository and tests must not read files outside tmp_path.
SEED = {
    "products": [
        {
            "id": product_id,
            "code": product_id,
            "name": name,
            "description": description,
            "tier_level": tier,
            "price": price,
            "currency": "RUB",
            "included_devices": 4,
            "extra_device_price": "50.00",
            "presentation": {
                "extra_device_rules": [
                    {"through_extra": 5, "price": "50.00"},
                    {"through_extra": 9, "price": "100.00"},
                    {"through_extra": None, "price": "150.00"},
                ]
            },
        }
        for product_id, name, description, tier, price in (
            ("standard", "Стандартный", "Для повседневного подключения.", 1, "99.00"),
            (
                "universal",
                "Универсальный",
                "Дополнительные способы подключения при ограничениях сети.",
                2,
                "249.00",
            ),
        )
    ],
    "settings": {
        "recurring": {"enabled": False},
        "periods": [
            {"days": 30, "months": 1, "discount_percent": "0"},
            {"days": 90, "months": 3, "discount_percent": "10"},
            {"days": 180, "months": 6, "discount_percent": "15"},
            {"days": 365, "months": 12, "discount_percent": "20"},
        ],
        "discounts": {
            "cap": "40",
            "bonus_cap": "50",
            "secondary": [],
            "referral_percent": "15",
            "loyalty_period_days": 30,
            "loyalty_milestones": [
                {"elapsed_periods": 2, "percent": "5"},
                {"elapsed_periods": 6, "percent": "10"},
                {"elapsed_periods": 12, "percent": "20"},
            ],
        },
    },
}


# Validation-only placeholder: local_test Settings accept only this synthetic address, and nothing
# connects with it (the fixtures pass their own Database to every service).

SYNTHETIC_DATABASE_URL = "postgresql+psycopg://synthetic@127.0.0.1:55439/sunrise_test_backend"


class SyntheticSettings(Settings):
    """Settings built only from explicit arguments: no environment, no .env, no instance file."""

    instance_config_path: str | None = None

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        return (init_settings,)


_SQLITE_DDL = {"active": False}


@compiles(BigInteger, "sqlite")
def _sqlite_bigint(type_, compiler, **kw):
    # SQLite only autoincrements an INTEGER PRIMARY KEY; its INTEGER is 64-bit anyway.
    # Active only while this module creates its own SQLite schema.
    return "INTEGER" if _SQLITE_DDL["active"] else compiler.visit_big_integer(type_, **kw)


def _as_utc(target, *_):
    for attribute in target.__mapper__.column_attrs:
        value = target.__dict__.get(attribute.key)
        if isinstance(value, datetime) and value.tzinfo is None:
            target.__dict__[attribute.key] = value.replace(tzinfo=UTC)


@contextmanager
def _postgres_database():
    """A fresh database with the production tables, cloned from a template this test process
    creates once (tests/postgres_fixtures.py)."""
    url = make_url(os.environ["SHOPBOT_TEST_POSTGRES_URL"])
    if url.get_backend_name() != "postgresql" or not (url.database or "").startswith(
        "shopbot_test_"
    ):
        pytest.fail(
            "Refusing to run destructive test cleanup outside a disposable shopbot_test_* database."
        )
    server = postgres_fixtures.server()
    server.make_template("shared", _production_template)
    # One test may hold two of these databases (shared_backend and panel28_workflow).
    clone = server.create(f"shared_{uuid4().hex[:8]}", template="shared")
    db = Database(clone)
    try:
        # Tables a module registered after the template was made; usually none.
        _production_tables(db)
        yield db
    finally:
        db.engine.dispose()
        server.drop(clone.database)


def _production_template(url):
    db = Database(url)
    try:
        _production_tables(db)
    finally:
        db.engine.dispose()


def _production_tables(db):
    """Every table the migrations give a production database, not only those of the modules
    imported so far: the port's checkout tables (`shop_bot.port.models`, shop_0021) register on
    import, and the support tables (shop_0029) keep their own metadata. Without them a test
    fails or passes depending on which test ran first."""
    import shop_bot.port.models  # noqa: F401  (registers its tables on `Base.metadata`)
    from shop_bot.standalone import support

    Base.metadata.create_all(db.engine)
    support.metadata.create_all(db.engine)


@contextmanager
def _sqlite_database(tmp_path):
    db = Database("sqlite:///" + str(tmp_path / "shared.db"))

    @event.listens_for(db.engine, "connect")
    def postgres_functions(connection, _):
        connection.create_function("pg_advisory_xact_lock", 1, lambda key: None)
        connection.create_function("pg_try_advisory_lock", 1, lambda key: 1)
        connection.create_function("pg_advisory_unlock", 1, lambda key: 1)
        connection.create_function("hashtextextended", 2, lambda value, seed: 0)
        connection.create_function("hashtext", 1, lambda value: 0)
        connection.create_function("to_regclass", 1, lambda name: None)
        connection.create_function(
            "split_part",
            3,
            lambda value, sep, n: (
                (value.split(sep) + [""] * n)[n - 1] if value is not None else None
            ),
        )
        connection.create_function("convert_to", 2, lambda value, encoding: value.encode())
        connection.create_function("sha256", 1, lambda value: hashlib.sha256(value).digest())
        connection.create_function("encode", 2, lambda value, kind: value.hex())

    # Two SQLite databases can be open in one test (shared_backend plus panel28_workflow): only the
    # first one registers the global UTC read-back hooks, and only it removes them.
    owns_hooks = not event.contains(Base, "load", _as_utc)
    if owns_hooks:
        event.listen(Base, "load", _as_utc, propagate=True)
        event.listen(Base, "refresh", _as_utc, propagate=True)
    try:
        _SQLITE_DDL["active"] = True
        try:
            import shop_bot.port.models  # noqa: F401  (its tables, whatever test ran first)

            Base.metadata.create_all(db.engine)
        finally:
            _SQLITE_DDL["active"] = False
        yield db
    finally:
        if owns_hooks:
            event.remove(Base, "load", _as_utc)
            event.remove(Base, "refresh", _as_utc)
        db.engine.dispose()


@contextmanager
def isolated_database(tmp_path):
    """PostgreSQL schema when SHOPBOT_TEST_POSTGRES_URL is set, otherwise SQLite in tmp_path."""
    manager = (
        _postgres_database()
        if os.environ.get("SHOPBOT_TEST_POSTGRES_URL")
        else _sqlite_database(tmp_path)
    )
    with manager as db:
        bootstrap(db, SEED)
        yield db
