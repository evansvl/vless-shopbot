"""Full offline suite with disposable PostgreSQL/Redis; no production mounts or ports."""

import os
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def ready(*command):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if (
            subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
            == 0
        ):
            return
        time.sleep(1)
    raise RuntimeError("Disposable test store failed to start.")


def main():
    targets = sys.argv[1:] or ["tests"]
    if any(
        not (value == "tests" or value.startswith("tests/")) or ".." in Path(value).parts
        for value in targets
    ):
        raise ValueError("Test targets must be repository-relative paths under tests/.")
    test_command = shlex.join(
        [
            "python",
            "-m",
            "pytest",
            *("/source/" + value for value in targets),
            "--rootdir=/source",
            "-o",
            "cache_dir=/tmp/pytestcache",
            "-q",
            "-n",
            "auto",
        ]
    )
    prefix = "shopbot-portcheck-" + uuid4().hex[:10]
    image = prefix + ":test"
    db, redis = prefix + "-db", prefix + "-redis"
    volumes = [prefix + "-pgdata", prefix + "-redisdata"]
    containers = []
    run("docker", "build", "-q", "-t", image, str(ROOT))
    try:
        with tempfile.TemporaryDirectory(prefix="shopbot-stores-") as directory:
            env = Path(directory) / "stores.env"
            pg_password, redis_password = secrets.token_hex(32), secrets.token_hex(32)
            env.write_text(
                "POSTGRES_USER=shopbot\nPOSTGRES_DB=shopbot_test_port\n"
                f"POSTGRES_PASSWORD={pg_password}\nREDIS_PASSWORD={redis_password}\n"
                f"SHOPBOT_TEST_POSTGRES_URL=postgresql+psycopg://shopbot:{pg_password}@{db}:5432/shopbot_test_port\n",
                encoding="utf-8",
            )
            os.chmod(env, 0o600)
            run("docker", "network", "create", prefix, stdout=subprocess.DEVNULL)
            try:
                for volume in volumes:
                    run("docker", "volume", "create", volume, stdout=subprocess.DEVNULL)
                for name, volume, mount, service_image, command in (
                    # Parallel workers (-n auto) hold more connections than the default 100. The data
                    # is thrown away: without fsync, DROP DATABASE of a test copy does not wait
                    # for a checkpoint on disk (about 25 s each under load).
                    (
                        db,
                        volumes[0],
                        "/var/lib/postgresql/data",
                        "postgres:17-alpine",
                        [
                            *("-c", "max_connections=500", "-c", "fsync=off"),
                            *("-c", "synchronous_commit=off", "-c", "full_page_writes=off"),
                        ],
                    ),
                    (
                        redis,
                        volumes[1],
                        "/data",
                        "redis:7.4-alpine",
                        [
                            "sh",
                            "-c",
                            'exec redis-server --appendonly yes --appendfsync always --requirepass "$REDIS_PASSWORD"',
                        ],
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
                        "-v",
                        volume + ":" + mount,
                        service_image,
                        *command,
                        stdout=subprocess.DEVNULL,
                    )
                ready(
                    "docker", "exec", db, "pg_isready", "-U", "shopbot", "-d", "shopbot_test_port"
                )
                ready(
                    "docker",
                    "exec",
                    redis,
                    "sh",
                    "-c",
                    'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli ping',
                )
                run(
                    "docker",
                    "exec",
                    redis,
                    "sh",
                    "-c",
                    'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli SET restart-proof retained',
                    stdout=subprocess.DEVNULL,
                )
                run("docker", "restart", redis, stdout=subprocess.DEVNULL)
                ready(
                    "docker",
                    "exec",
                    redis,
                    "sh",
                    "-c",
                    'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli ping',
                )
                result = run(
                    "docker",
                    "exec",
                    redis,
                    "sh",
                    "-c",
                    'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli GET restart-proof',
                    capture_output=True,
                )
                assert result.stdout.strip() == "retained"
                print(
                    "Disposable PostgreSQL/Redis ready; Redis restart persistence passed.",
                    flush=True,
                )
                run(
                    "docker",
                    "run",
                    "--rm",
                    "--user",
                    "0",
                    "--network",
                    prefix,
                    "--env-file",
                    str(env),
                    "-v",
                    str(ROOT) + ":/source:ro",
                    image,
                    "sh",
                    "-ec",
                    "pip install -q --target /tmp/testdeps pytest pytest-asyncio pytest-xdist 'fakeredis[lua]' hypothesis >/tmp/testdeps.log 2>&1; "
                    "PYTHONPATH=/tmp/testdeps " + test_command,
                )
            finally:
                for name in reversed(containers):
                    subprocess.run(
                        ["docker", "rm", "-f", name], check=False, stdout=subprocess.DEVNULL
                    )
                for volume in volumes:
                    subprocess.run(
                        ["docker", "volume", "rm", volume], check=False, stdout=subprocess.DEVNULL
                    )
                subprocess.run(
                    ["docker", "network", "rm", prefix], check=False, stdout=subprocess.DEVNULL
                )
    finally:
        run("docker", "image", "rm", image, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
