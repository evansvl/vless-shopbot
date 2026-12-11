"""Fixtures of the standalone tests on a real Postgres server.

Set `SHOPBOT_TEST_PG_BASE_URL` to a server URL whose role may create databases, for example
`postgresql+psycopg://user:password@127.0.0.1:5432`; without it every test here is skipped.
Each run creates databases named `shopbot_test_standalone_<run>_*` (prefix from
`SHOPBOT_TEST_PG_DB_PREFIX`) and drops them at the end; it never touches other databases.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy.engine import URL

from .databases import BASE_URL_ENV, Postgres
from .harness import StandaloneHarness
from .installation import running_installation  # noqa: F401 -- a fixture of the directory


@pytest.fixture(scope="session")
def standalone_postgres() -> Iterator[Postgres]:
    """The test server with a template database migrated to the Alembic head."""
    postgres = Postgres.from_env()
    if postgres is None:
        pytest.skip(f"Set {BASE_URL_ENV} to a Postgres server for the standalone tests.")
    try:
        postgres.migrate_template()
        yield postgres
    finally:
        postgres.close()


@pytest.fixture
def standalone_database(standalone_postgres: Postgres) -> Iterator[URL]:
    """A fresh database at the Alembic head for one test, dropped afterwards."""
    url = standalone_postgres.create("db")
    try:
        yield url
    finally:
        standalone_postgres.drop(url.database or "")


@pytest.fixture
def standalone_harness(standalone_postgres: Postgres) -> Iterator[StandaloneHarness]:
    """`contracts.Harness` over the standalone ports; every shop is a fresh database."""
    harness = StandaloneHarness(standalone_postgres)
    try:
        yield harness
    finally:
        harness.close()
