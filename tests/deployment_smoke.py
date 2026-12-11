"""Run manually with Python and Docker: isolated Compose, persistence, shutdown and installer."""

import json
import pathlib
import subprocess
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor

ROOT = pathlib.Path(__file__).resolve().parents[1]


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def main():
    project = "shopbot-smoke-" + uuid.uuid4().hex[:10]
    image = project + ":test"
    run("docker", "build", "-q", "-t", image, str(ROOT))
    try:
        with tempfile.TemporaryDirectory(prefix="shopbot-smoke-") as directory:
            temp = pathlib.Path(directory)
            (temp / ".env").write_text(
                "POSTGRES_ADMIN_PASSWORD=smoke-postgres-admin-secret-00000000000000000000000000000\nPOSTGRES_PASSWORD=smoke-postgres-secret-0000000000000000000000000000000000\nREDIS_PASSWORD=smoke-redis-secret-0000000000000000000000000000000000\nSESSION_SECRET=smoke-test-secret-0000000000000000000000000000000000\nPANEL_PASSWORD=smoke-test-password-only\nBOT_AUTOSTART=false\nAPPLICATION_URL=http://localhost:3002\nWEB_PORT=3002\nCOOKIE_SECURE=false\n"
            )
            compose = (
                (ROOT / "docker-compose.yml")
                .read_text()
                .replace("build: .", "image: " + image)
                .replace("./data:/app/data", "test_data:/app/data")
                .replace(
                    "./deployment/postgres-init.sh",
                    (ROOT / "deployment/postgres-init.sh").as_posix(),
                )
                .replace("127.0.0.1:${WEB_PORT:-3002}:${WEB_PORT:-3002}", "127.0.0.1:0:3002")
            )
            (temp / "compose.yml").write_text(compose + "\n  test_data:\n")
            command = ["docker", "compose", "-p", project, "-f", str(temp / "compose.yml")]
            try:
                run(*command, "config", "--quiet")
                run(*command, "up", "-d", "--wait", "--wait-timeout", "90", "postgres", "redis")
                # Simulate interruption after role creation but before CREATE DATABASE.
                run(
                    *command,
                    "exec",
                    "-T",
                    "postgres",
                    "sh",
                    "-ec",
                    'psql --username postgres --set ON_ERROR_STOP=1 --set app_password="$SHOPBOT_DB_PASSWORD"',
                    input="CREATE ROLE shopbot LOGIN PASSWORD :'app_password' NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;\n",
                )
                with ThreadPoolExecutor(2) as pool:
                    list(
                        pool.map(
                            lambda _: run(
                                *command,
                                "run",
                                "--rm",
                                "--no-deps",
                                "bootstrap",
                                capture_output=True,
                            ),
                            range(2),
                        )
                    )
                run(*command, "up", "-d", "--wait", "--wait-timeout", "90")
                wrong_password = "wrong-test-store-password-0000000000000000000000000000"
                rejected = subprocess.run(
                    [
                        *command,
                        "run",
                        "--rm",
                        "--no-deps",
                        "-e",
                        "SHOPBOT_DB_PASSWORD=" + wrong_password,
                        "bootstrap",
                    ],
                    capture_output=True,
                    text=True,
                )
                assert rejected.returncode != 0
                assert wrong_password not in rejected.stdout + rejected.stderr
                run(
                    *command,
                    "exec",
                    "-T",
                    "bot",
                    "python",
                    "-c",
                    "import os; from sqlalchemy import create_engine, text; "
                    "from sqlalchemy.orm import Session; from redis import Redis; "
                    "from shop_bot.port.stores import StoreSettings; from vless_shopbot_infrastructure.db import Account; "
                    "s=StoreSettings(); e=create_engine(s.postgres_url()); c=e.connect(); "
                    "from alembic.config import Config; from alembic.script import ScriptDirectory; "
                    "import pathlib, vless_shopbot_infrastructure.migrations as m; cfg=Config(); "
                    "cfg.set_main_option('script_location', str(pathlib.Path(m.__file__).parent)); "
                    "head=ScriptDirectory.from_config(cfg).get_current_head(); "
                    "assert c.scalar(text('SELECT version_num FROM v5_alembic_version'))==head, head; "
                    "assert not c.scalar(text('SELECT rolsuper OR rolcreatedb OR rolcreaterole FROM pg_roles WHERE rolname=current_user')); "
                    "assert not os.environ.get('POSTGRES_ADMIN_PASSWORD'); c.close(); "
                    "session=Session(e); session.add(Account(id=7654321, telegram_id=7654321)); session.commit(); session.close(); "
                    "r=Redis.from_url(s.redis_url()); r.set('deployment-restart-proof','retained'); r.close(); e.dispose()",
                )
                run(
                    *command,
                    "exec",
                    "-T",
                    "bot",
                    "python",
                    "-c",
                    "import urllib.request; from shop_bot.db.repositories import register_user_if_not_exists; register_user_if_not_exists(7654321,'persistent'); assert b'ok' in urllib.request.urlopen('http://localhost:3002/healthz').read()",
                )
                run(*command, "restart")
                run(*command, "up", "-d", "--wait", "--wait-timeout", "90")
                run(
                    *command,
                    "exec",
                    "-T",
                    "bot",
                    "python",
                    "-c",
                    "from sqlalchemy import create_engine, text; from redis import Redis; "
                    "from shop_bot.port.stores import StoreSettings; s=StoreSettings(); e=create_engine(s.postgres_url()); c=e.connect(); "
                    "assert c.scalar(text('SELECT telegram_id FROM v5_accounts WHERE id=7654321'))==7654321; c.close(); e.dispose(); "
                    "r=Redis.from_url(s.redis_url()); assert r.get('deployment-restart-proof')==b'retained'; r.close()",
                )
                run(
                    *command,
                    "exec",
                    "-T",
                    "bot",
                    "python",
                    "-c",
                    "from shop_bot.db.repositories import get_user; assert get_user(7654321)['username']=='persistent'",
                )
                # Match the production installer's private data directory and dropped capabilities.
                run(
                    *command,
                    "exec",
                    "-T",
                    "bot",
                    "python",
                    "-c",
                    "import os; os.chmod('/app/data',0o700)",
                )
                run(
                    *command,
                    "run",
                    "--rm",
                    "--no-deps",
                    "--user",
                    "0",
                    "bot",
                    "python",
                    "-c",
                    "import os; assert not os.access('/app/data/users.db', os.R_OK)",
                )
                run(
                    *command,
                    "run",
                    "--rm",
                    "--no-deps",
                    "-v",
                    project + "_test_data:/backup",
                    "bot",
                    "python",
                    "-m",
                    "shop_bot.db.backup",
                    "/app/data/users.db",
                    "/backup/capability-backup.db",
                )
                run(
                    *command,
                    "exec",
                    "-T",
                    "bot",
                    "python",
                    "-c",
                    "import sqlite3; c=sqlite3.connect('/app/data/capability-backup.db'); assert c.execute('SELECT username FROM users WHERE telegram_id=7654321').fetchone()[0]=='persistent'; c.close()",
                )
                run(*command, "stop")
                result = run(*command, "ps", "-a", "--format", "json", "bot", capture_output=True)
                assert json.loads(result.stdout)["ExitCode"] == 0
                logs = run(*command, "logs", "--no-color", capture_output=True).stdout
                assert "Traceback" not in logs and "level=ERROR" not in logs, logs
                assert all(
                    value not in logs
                    for value in (
                        "smoke-postgres-secret-",
                        "smoke-postgres-admin-secret-",
                        "smoke-redis-secret-",
                        wrong_password,
                    )
                )
            finally:
                run(*command, "down", "-v", "--remove-orphans")
        run(
            "docker",
            "run",
            "--rm",
            "--user",
            "0",
            "-e",
            "SHOPBOT_INSTALLER_TEST_CONTAINER=1",
            "-v",
            str(ROOT) + ":/source:ro",
            image,
            "bash",
            "/source/tests/installer_smoke.sh",
        )
        print("Docker startup, restart persistence, clean shutdown and installer harness passed")
    finally:
        run("docker", "image", "rm", image)


if __name__ == "__main__":
    main()
