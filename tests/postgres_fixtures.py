"""Databases already at the Alembic head, for tests that need the schema but do not test it.

Imported by tests/conftest.py. Each test process migrates one template database once and gives
every test a clone of it (`CREATE DATABASE ... TEMPLATE`, tens of milliseconds) instead of running
the migrations again in a fresh schema (about a second). Tests of the migrations themselves keep
the empty schema of `test_port_postgres.postgres` and run the real migrations.

Needs `SHOPBOT_TEST_POSTGRES_URL` (a `shopbot_test_*` database) like the other Postgres tests,
and a role that may create databases. The databases are made on the server of
`SHOPBOT_TEST_PG_BASE_URL`, or of `SHOPBOT_TEST_POSTGRES_URL` when the base URL is not set, all
named `shopbot_test_port_<run>_*`, and dropped at the end.

Other templates of the same server (`server().make_template`): the fca70ae dump restored once
(`test_upgrade_v300.restored`) and the production tables of the shared backend
(`port_reference.test_shared_backend`).
"""

from __future__ import annotations

import atexit
import os
from collections.abc import Iterator

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url
from standalone.databases import BASE_URL_ENV, Postgres

DATABASE_ENV = "SHOPBOT_TEST_POSTGRES_URL"


_server: Postgres | None = None


def server() -> Postgres:
    """The test server of this process, made on first use; its databases go at exit."""
    global _server
    if _server is None:
        url = make_url(os.environ[DATABASE_ENV])
        _server = Postgres(os.environ.get(BASE_URL_ENV) or url, prefix="shopbot_test_port_")
        atexit.register(_server.close)
    return _server


def pytest_sessionfinish(session: pytest.Session) -> None:
    """Drops this process's databases; the exit handler is only a fallback."""
    global _server
    if _server is not None:
        _server.close()
        _server = None


@pytest.fixture(scope="session")
def migrated_template() -> Postgres:
    """The test server with this process's template database at the Alembic head."""
    configured = os.environ.get(DATABASE_ENV)
    if not configured:
        pytest.skip(f"Set {DATABASE_ENV} to a disposable shopbot_test_* database.")
    url = make_url(configured)
    if url.get_backend_name() != "postgresql" or not (url.database or "").startswith(
        "shopbot_test_"
    ):
        pytest.fail("Refusing to run outside a disposable shopbot_test_* database.")
    server().migrate_template()
    return server()


@pytest.fixture
def migrated_postgres(migrated_template: Postgres) -> Iterator[Engine]:
    """An engine on a fresh database at the Alembic head, dropped after the test."""
    url = migrated_template.create("db")
    engine = create_engine(url, hide_parameters=True)
    try:
        yield engine
    finally:
        engine.dispose()
        migrated_template.drop(url.database or "")
