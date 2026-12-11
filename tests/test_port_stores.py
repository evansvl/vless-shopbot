"""Deployment configuration and safe, explicit migration entry point."""

from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from shop_bot.port.stores import StoreSettings
from vless_shopbot_infrastructure.migrations import upgrade


def settings(**values):
    return StoreSettings(
        _env_file=None,
        postgres_password="test-only-pg-secret-" + "p" * 40,
        redis_password="test-only-redis-secret-" + "r" * 40,
        **values,
    )


def test_store_passwords_are_required_and_redacted():
    with pytest.raises(ValidationError) as exc:
        StoreSettings(_env_file=None, postgres_password="secret-too-short", redis_password="x")
    assert "secret-too-short" not in str(exc.value)
    value = settings()
    assert value.postgres_password.get_secret_value() not in repr(value)
    assert value.redis_password.get_secret_value() not in repr(value)
    assert value.postgres_password.get_secret_value() not in str(value.postgres_url())


@pytest.mark.parametrize(
    "key,value",
    [
        ("postgres_host", "db/other"),
        ("redis_host", "x@evil"),
        ("postgres_db", "x\n"),
        ("postgres_user", "postgres"),
        ("postgres_db", "postgres"),
        ("postgres_user", "shop-bot"),
    ],
)
def test_store_identifiers_cannot_inject_urls_or_commands(key, value):
    with pytest.raises(ValidationError):
        settings(**{key: value})


def test_database_password_is_not_interpolated_into_a_url():
    value = StoreSettings(
        _env_file=None, postgres_password="@:/?#%" * 8, redis_password="@:/?#%" * 8
    )
    assert value.postgres_url().password == "@:/?#%" * 8
    assert value.redis_url().startswith("redis://:%40%3A%2F%3F%23%25")
    assert "@redis:6379/0" in value.redis_url()


def test_postgres_migrations_never_touch_sqlite():
    engine = Mock()
    engine.dialect.name = "sqlite"
    with pytest.raises(ValueError, match="SQLite archive"):
        upgrade(engine)
    engine.begin.assert_not_called()
