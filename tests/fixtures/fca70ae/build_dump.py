"""Rebuild shop_0023.dump: the database of commit fca70ae filled through its own services.

Run from the repository root: python tests/fixtures/fca70ae/build_dump.py

The commit is checked out from this repository with `git worktree add` into a temporary
directory, its Dockerfile builds the image, and seed.py runs in that image next to a disposable
PostgreSQL and Redis (unique names, random passwords, no published ports). Everything Docker
and git create here is removed at the end, also on failure.
"""

import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
COMMIT = "fca70ae"
POSTGRES_IMAGE = "postgres:17-alpine"
REDIS_IMAGE = "redis:7.4-alpine"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def ready(*command):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if subprocess.run(command, capture_output=True).returncode == 0:
            return
        time.sleep(1)
    raise RuntimeError("Disposable store failed to start.")


def portable(sql):
    """pg_restore's plain SQL without session settings, psql meta-commands or a fixed schema.

    The test image has no PostgreSQL client tools, so the upgrade test executes this text with
    the driver, inside a fresh schema chosen by search_path.
    """
    kept, inside, data = [], False, False
    for line in sql.splitlines():
        if not inside:
            # Only lines between statements are dropped; string values may span lines.
            if (
                not line.strip()
                or line.startswith(("SET ", "\\", "--"))
                or line.startswith("SELECT pg_catalog.set_config(")
            ):
                continue
            data = line.startswith("INSERT INTO public.")
            if data:
                line = "INSERT INTO " + line.removeprefix("INSERT INTO public.")
        if not data:
            line = re.sub(r"\bpublic\.", "", line)
        kept.append(line)
        inside = not line.endswith(";")
    return "\n".join(kept) + "\n"


def psql(db, sql):
    return run(
        "docker",
        "exec",
        "-i",
        db,
        "psql",
        "-U",
        "shopbot",
        "-d",
        "shopbot",
        "-v",
        "ON_ERROR_STOP=1",
        "-At",
        input=sql,
        capture_output=True,
        text=True,
    ).stdout


def digest_sql(table, columns):
    """The same query runs in tests/test_upgrade_v300.py; columns added later do not count."""
    names = ", ".join(f'"{name}"' for name in columns)
    return (
        "SELECT md5(coalesce(string_agg(r, chr(10) ORDER BY r COLLATE \"C\"), '')) "
        f'FROM (SELECT json_build_array({names})::text AS r FROM "{table}") AS rows'
    )


def table_columns(db, schema):
    output = psql(
        db,
        "SELECT c.table_name, string_agg(c.column_name, ',' ORDER BY c.ordinal_position) "
        "FROM information_schema.columns c JOIN pg_tables t "
        "ON t.schemaname = c.table_schema AND t.tablename = c.table_name "
        f"WHERE c.table_schema = '{schema}' GROUP BY c.table_name ORDER BY c.table_name;",
    )
    return {
        table: names.split(",")
        for table, names in (line.split("|", 1) for line in output.splitlines())
    }


def digests(db, schema, columns):
    """md5 of every table's rows over its shop_0023 columns, rendered by PostgreSQL."""
    statements = [f"SET search_path TO {schema};", "SET TIME ZONE 'UTC';"]
    statements += [
        f"SELECT '{table}', ({digest_sql(table, names)});" for table, names in columns.items()
    ]
    output = psql(db, "\n".join(statements))
    return dict(line.split("|", 1) for line in output.splitlines() if "|" in line)


def main():
    prefix = "shopbot-fixture-" + uuid4().hex[:10]
    image, db, redis = prefix + ":" + COMMIT, prefix + "-db", prefix + "-redis"
    with tempfile.TemporaryDirectory(prefix="shopbot-fca70ae-") as directory:
        worktree = Path(directory) / "source"
        run("git", "-C", str(ROOT), "worktree", "add", "--detach", str(worktree), COMMIT)
        containers = []
        try:
            run("docker", "build", "-q", "-t", image, str(worktree), stdout=subprocess.DEVNULL)
            pg_password, redis_password = secrets.token_hex(32), secrets.token_hex(32)
            env = Path(directory) / "seed.env"
            env.write_text(
                "\n".join(
                    [
                        "POSTGRES_USER=shopbot",
                        "POSTGRES_DB=shopbot",
                        "POSTGRES_PASSWORD=" + pg_password,
                        "REDIS_PASSWORD=" + redis_password,
                        f"SEED_POSTGRES_URL=postgresql+psycopg://shopbot:{pg_password}@{db}:5432/shopbot",
                        f"SEED_REDIS_URL=redis://:{redis_password}@{redis}:6379/0",
                        "DATABASE_PATH=/tmp/users.db",
                        "APPLICATION_URL=https://vpn.example.com",
                        "CUSTOMER_RUNTIME=false",
                        "SESSION_SECRET=" + secrets.token_hex(32),
                        "PANEL_PASSWORD=" + secrets.token_hex(16),
                        # Secrets reach the services only through the environment and are not
                        # written to the database; the dump keeps only fixed fake settings.
                        "TELEGRAM_BOT_TOKEN=7000000001:" + secrets.token_urlsafe(26),
                        "REMNAWAVE_API_TOKEN=" + secrets.token_hex(32),
                        "PLATEGA_SECRET=" + secrets.token_hex(32),
                        "CRYPTOBOT_TOKEN=" + secrets.token_hex(32),
                        "HELEKET_API_KEY=" + secrets.token_hex(32),
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            os.chmod(env, 0o600)
            run("docker", "network", "create", prefix, stdout=subprocess.DEVNULL)
            for name, service_image, command in (
                (db, POSTGRES_IMAGE, []),
                (
                    redis,
                    REDIS_IMAGE,
                    ["sh", "-c", 'exec redis-server --requirepass "$REDIS_PASSWORD"'],
                ),
            ):
                containers.append(name)
                run(
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    name,
                    "--network",
                    prefix,
                    "--env-file",
                    str(env),
                    "--tmpfs",
                    "/var/lib/postgresql/data" if name == db else "/data",
                    service_image,
                    *command,
                    stdout=subprocess.DEVNULL,
                )
            ready("docker", "exec", db, "pg_isready", "-U", "shopbot", "-d", "shopbot")
            ready("docker", "exec", db, "psql", "-U", "shopbot", "-d", "shopbot", "-c", "SELECT 1")
            ready(
                "docker",
                "exec",
                redis,
                "sh",
                "-c",
                'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli ping | grep -q PONG',
            )
            seeded = run(
                "docker",
                "run",
                "--rm",
                "--network",
                prefix,
                "--env-file",
                str(env),
                "-v",
                str(HERE / "seed.py") + ":/seed/seed.py:ro",
                image,
                "python",
                "/seed/seed.py",
                capture_output=True,
                text=True,
            )
            manifest = json.loads(seeded.stdout.strip().splitlines()[-1])
            dump = run(
                "docker",
                "exec",
                db,
                "pg_dump",
                "-U",
                "shopbot",
                "-d",
                "shopbot",
                "--format=custom",
                "--compress=9",
                "--no-owner",
                "--no-privileges",
                "--column-inserts",
                capture_output=True,
            ).stdout
            sql = run(
                "docker",
                "exec",
                "-i",
                db,
                "pg_restore",
                "--no-owner",
                "--no-privileges",
                "--file=-",
                input=dump,
                capture_output=True,
            ).stdout.decode()
            portable_sql = portable(sql)
            # Self-check: the portable SQL restored into another schema has the same rows.
            run(
                "docker",
                "exec",
                "-i",
                db,
                "psql",
                "-q",
                "-U",
                "shopbot",
                "-d",
                "shopbot",
                "-v",
                "ON_ERROR_STOP=1",
                "-1",
                "-c",
                "CREATE SCHEMA fixture_check",
                "-c",
                "SET search_path TO fixture_check",
                "-f",
                "-",
                input=portable_sql,
                capture_output=True,
                text=True,
            )
            manifest["columns"] = table_columns(db, "public")
            manifest["digests"] = digests(db, "public", manifest["columns"])
            if (
                table_columns(db, "fixture_check") != manifest["columns"]
                or digests(db, "fixture_check", manifest["columns"]) != manifest["digests"]
                or set(manifest["digests"]) != set(manifest["counts"])
            ):
                raise SystemExit("The portable SQL does not reproduce the seeded database.")
            (HERE / "shop_0023.dump").write_bytes(dump)
            (HERE / "shop_0023.sql").write_text(portable_sql, encoding="utf-8")
            (HERE / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        except subprocess.CalledProcessError as error:
            # Driver and service errors are shown; the env file with passwords is never printed.
            output = error.stderr or ""
            sys.stderr.write(output.decode() if isinstance(output, bytes) else output)
            raise SystemExit(f"{error.cmd[:3]} failed with exit code {error.returncode}") from None
        finally:
            for name in reversed(containers):
                subprocess.run(["docker", "rm", "-f", "-v", name], capture_output=True)
            subprocess.run(["docker", "network", "rm", prefix], capture_output=True)
            subprocess.run(["docker", "image", "rm", image], capture_output=True)
            subprocess.run(
                ["git", "-C", str(ROOT), "worktree", "remove", "--force", str(worktree)],
                capture_output=True,
            )
            subprocess.run(["git", "-C", str(ROOT), "worktree", "prune"], capture_output=True)
    print(f"Wrote {HERE / 'shop_0023.dump'} ({len(dump)} bytes) and the manifest.")


if __name__ == "__main__":
    main()
