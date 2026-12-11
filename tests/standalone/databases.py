"""Disposable Postgres databases for the standalone tests.

The server comes from `SHOPBOT_TEST_PG_BASE_URL` (a URL with a role that may create databases;
its own database, if any, is only used to send CREATE and DROP). Every database made here is
named `<prefix><run id>_<label>`, where the prefix starts with `shopbot_test_`
(`SHOPBOT_TEST_PG_DB_PREFIX`, default `shopbot_test_standalone_`). One run migrates a template
database to the Alembic head once and clones it for each test or shop, and drops only the
databases it created itself.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.pool import NullPool

from vless_shopbot_infrastructure.migrations import upgrade

BASE_URL_ENV = "SHOPBOT_TEST_PG_BASE_URL"
PREFIX_ENV = "SHOPBOT_TEST_PG_DB_PREFIX"
DEFAULT_PREFIX = "shopbot_test_standalone_"
_NAME = re.compile(r"shopbot_test_[a-z0-9_]{1,40}")


class Postgres:
    """Creates and drops `shopbot_test_*` databases of one test run on one server."""

    def __init__(self, base_url: str | URL, prefix: str = DEFAULT_PREFIX):
        url = make_url(base_url)
        if url.get_backend_name() != "postgresql":
            raise ValueError(f"{BASE_URL_ENV} must point to PostgreSQL")
        if not _NAME.fullmatch(prefix):
            raise ValueError(f"database prefix must match {_NAME.pattern}")
        self.base_url = url
        self.run = f"{prefix}{uuid4().hex[:8]}"
        self.admin = create_engine(
            url.set(database=url.database or "postgres"),
            isolation_level="AUTOCOMMIT",
            poolclass=NullPool,
            hide_parameters=True,
        )
        self.template: str | None = None
        self.templates: dict[str, str] = {}
        self.created: list[str] = []

    @classmethod
    def from_env(cls) -> Postgres | None:
        """None when `SHOPBOT_TEST_PG_BASE_URL` is not set."""
        base = os.environ.get(BASE_URL_ENV)
        if not base:
            return None
        return cls(base, os.environ.get(PREFIX_ENV) or DEFAULT_PREFIX)

    def url(self, name: str) -> URL:
        return self.base_url.set(database=name)

    def migrate_template(self) -> str:
        """Creates the run's template database and upgrades it to the Alembic head."""
        if self.template is None:
            name = self._create(f"{self.run}_tmpl", template=None)
            engine = create_engine(self.url(name), poolclass=NullPool, hide_parameters=True)
            try:
                upgrade(engine)
            finally:
                engine.dispose()
            self.template = name
        return self.template

    def make_template(self, label: str, build: Callable[[URL], None]) -> str:
        """The run's template database `label`, filled once by `build(url)`."""
        if label not in self.templates:
            name = self._create(f"{self.run}_t_{self._label(label)}", template=None)
            build(self.url(name))
            self.templates[label] = name
        return self.templates[label]

    def create(self, label: str, template: str | None = None) -> URL:
        """A new database cloned from `template` (a `make_template` label) or, by default, from
        the template at the Alembic head."""
        source = self.templates[template] if template else self.migrate_template()
        name = self._create(f"{self.run}_{self._label(label)}", template=source)
        return self.url(name)

    @staticmethod
    def _label(label: str) -> str:
        if not re.fullmatch(r"[a-z0-9_]{1,16}", label):
            raise ValueError("database label must be short lowercase letters, digits or _")
        return label

    def drop(self, name: str) -> None:
        """Drops a database this run created; anything else is refused."""
        if name not in self.created:
            raise ValueError(f"refusing to drop {name!r}: not created by this run")
        with self.admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        self.created.remove(name)

    def close(self) -> None:
        """Drops every database of the run, the template last."""
        for name in reversed(list(self.created)):
            self.drop(name)
        self.template = None
        self.templates.clear()
        self.admin.dispose()

    def _create(self, name: str, template: str | None) -> str:
        if not _NAME.fullmatch(name) or not name.startswith(self.run) or len(name) > 63:
            raise ValueError(f"refusing to create {name!r}")
        clause = f' TEMPLATE "{template}"' if template else ""
        with self.admin.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"{clause}'))
        self.created.append(name)
        return name
