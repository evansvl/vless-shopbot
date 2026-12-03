"""Run a command with the Postgres test URLs set: python tests/with_postgres.py COMMAND...

- `SHOPBOT_TEST_PG_BASE_URL` and `SHOPBOT_TEST_POSTGRES_URL` both set: the command runs as is.
- Only the base URL set: a `shopbot_test_port_<id>` database is created on that server for
  `SHOPBOT_TEST_POSTGRES_URL` and dropped afterwards.
- Neither set: a disposable PostgreSQL 17 container is started on a free local port, with its
  data in memory and durability off (fsync, synchronous_commit, full_page_writes), and removed
  afterwards. Needs Docker.

The URLs carry a password: they are passed in the environment and never printed.
"""

from __future__ import annotations

import os
import secrets
import signal
import subprocess
import sys
import time
from uuid import uuid4

BASE_ENV, DATABASE_ENV = "SHOPBOT_TEST_PG_BASE_URL", "SHOPBOT_TEST_POSTGRES_URL"
IMAGE = "postgres:17-alpine"
USER = "shopbot_test"


def _sql(base: str, statement: str) -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.pool import NullPool

    url = make_url(base)
    engine = create_engine(
        url.set(database=url.database or "postgres"),
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
        hide_parameters=True,
    )
    try:
        with engine.connect() as connection:
            connection.execute(text(statement))
    finally:
        engine.dispose()


def _wait(base: str, container: str) -> None:
    deadline = time.monotonic() + 90
    while True:
        try:
            _sql(base, "SELECT 1")
            return
        except Exception:
            if time.monotonic() > deadline:
                logs = subprocess.run(["docker", "logs", container], capture_output=True, text=True)
                raise SystemExit(f"Postgres container did not start:\n{logs.stderr[-2000:]}")
            time.sleep(0.2)


def _container(name: str) -> str:
    """Starts the container `name`; returns the base URL."""
    password = secrets.token_hex(24)
    subprocess.run(
        [
            *("docker", "run", "-d", "--rm", "--name", name, "-p", "127.0.0.1::5432"),
            *("--tmpfs", "/var/lib/postgresql/data:size=4g", "-e", f"POSTGRES_USER={USER}"),
            *("-e", "POSTGRES_PASSWORD", "-e", "POSTGRES_DB=postgres", IMAGE),
            *("-c", "fsync=off", "-c", "synchronous_commit=off", "-c", "full_page_writes=off"),
            *("-c", "max_connections=500"),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        env=os.environ | {"POSTGRES_PASSWORD": password},
    )
    port = (
        subprocess.run(
            ["docker", "port", name, "5432/tcp"], capture_output=True, text=True, check=True
        )
        .stdout.split()[0]
        .rpartition(":")[2]
    )
    base = f"postgresql+psycopg://{USER}:{password}@127.0.0.1:{port}"
    _wait(base, name)
    return base


def main(command: list[str]) -> int:
    if not command:
        raise SystemExit(__doc__)
    from sqlalchemy.engine import make_url

    # Killed by make or the terminal: clean up as on any other exit.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    env = dict(os.environ)
    container = database = None
    try:
        if not env.get(BASE_ENV) and not env.get(DATABASE_ENV):
            # Named before it starts, so a failed start is removed too.
            container = f"shopbot-test-pg-{uuid4().hex[:10]}"
            env[BASE_ENV] = _container(container)
            print(f"Disposable Postgres container {container} started.", flush=True)
        if env.get(BASE_ENV) and not env.get(DATABASE_ENV):
            database = f"shopbot_test_port_{uuid4().hex[:10]}"
            _sql(env[BASE_ENV], f'CREATE DATABASE "{database}"')
            url = make_url(env[BASE_ENV]).set(database=database)
            env[DATABASE_ENV] = url.render_as_string(hide_password=False)
        return subprocess.run(command, env=env).returncode
    finally:
        if database and not container:
            _sql(env[BASE_ENV], f'DROP DATABASE IF EXISTS "{database}" WITH (FORCE)')
        if container:
            subprocess.run(["docker", "rm", "-f", container], capture_output=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
