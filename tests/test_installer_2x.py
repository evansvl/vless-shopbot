"""install.sh refuses a folder with a 2.x (3x-ui) install and leaves it untouched (owner, 7.12.2026).

v3.0.0 is a new project on Remnawave; nothing is imported from 2.x. The 2.x layout comes from tag
v2.1.3: the database is `users.db` at the project root (`/app/project/users.db` in its compose
file), its schema is tests/fixtures/legacy.sql (`xui_hosts`, `vpn_keys`, `plans`), and its code has
`src/shop_bot/data_manager/database.py` and `src/shop_bot/modules/xui_api.py`. v1.0.x has the same
layout and code; its database has `vpn_keys` but no `xui_hosts` (tag v1.0.0).

The installer runs for real under bash, with docker, git, apt and the other system commands
replaced by stubs that only log their call. The refusal must come before any of them.
"""

import hashlib
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from shop_bot.db.migrations import SCHEMA

# install.sh is a Linux script: these tests drive it with bash and stub commands. Windows CI has
# neither, and `os.geteuid` does not exist there; test_preflight.py imports the fixtures only.
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="install.sh runs on Linux only")
AS_ROOT = getattr(os, "geteuid", lambda: -1)() == 0

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "install.sh"
LEGACY_SQL = Path(__file__).parent / "fixtures" / "legacy.sql"
REFUSAL = (
    "v3.0.0 — новая версия на Remnawave, обновление с 2.x (3x-ui) не поддерживается. "
    "Поставьте 3.0.0 в новую папку с новой базой. 2.x продолжит работать как есть."
)
STUBS = (
    "docker",
    "docker-compose",
    "git",
    "apt-get",
    "apt-cache",
    "systemctl",
    "curl",
    "flock",
    "nginx",
    "certbot",
    "openssl",
    "sudo",
)
# The schema of tag v1.0.0, src/shop_bot/data_manager/database.py.
V1_SQL = """
CREATE TABLE IF NOT EXISTS users (
    telegram_id INTEGER PRIMARY KEY, username TEXT, total_spent REAL DEFAULT 0,
    total_months INTEGER DEFAULT 0, trial_used BOOLEAN DEFAULT 0,
    agreed_to_terms BOOLEAN DEFAULT 0
);
CREATE TABLE IF NOT EXISTS vpn_keys (
    key_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    xui_client_uuid TEXT NOT NULL,
    key_email TEXT NOT NULL UNIQUE,
    expiry_date TIMESTAMP,
    created_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS bot_settings (key TEXT PRIMARY KEY, value TEXT);
"""
NGINX_MARKER = "# Managed by VLESS Shop Bot installer"
V2_COMPOSE = (
    "services:\n  bot:\n    build: .\n    restart: unless-stopped\n    ports:\n"
    "      - '1488:1488'\n    volumes:\n      - .:/app/project\n      - /app/.venv\n"
)


def legacy_db(path, rows=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(LEGACY_SQL.read_text())
        if rows:
            conn.execute("INSERT INTO users(telegram_id,username) VALUES (999,'old')")
            conn.execute("INSERT INTO xui_hosts VALUES ('old','https://panel.invalid','u','p',1)")
            conn.execute(
                "INSERT INTO vpn_keys(user_id,host_name,xui_client_uuid,key_email,expiry_date)"
                " VALUES (999,'old','uuid','old@mail','2030-01-01 00:00:00')"
            )
            conn.execute(
                "INSERT INTO plans(host_name,plan_name,months,price) VALUES ('old','M',1,2)"
            )
    conn.close()


def v1_db(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(V1_SQL)
        conn.execute("INSERT INTO users(telegram_id,username) VALUES (999,'old')")
        conn.execute(
            "INSERT INTO vpn_keys(user_id,xui_client_uuid,key_email) VALUES (999,'uuid','old@mail')"
        )
    conn.close()


def v3_db(path, archived_2x=False):
    """A 3.0.0 SQLite database; `archived_2x`: tables an earlier 3.0.0 build archived on import."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        if archived_2x:
            conn.executescript(LEGACY_SQL.read_text())
            for name in ("users", "plans", "vpn_keys", "xui_hosts"):
                conn.execute(f"ALTER TABLE {name} RENAME TO archive_{name}")
        for statement in SCHEMA:
            conn.execute(statement)
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO schema_migrations VALUES (6)")
    conn.close()


def checkout_2x(root):
    (root / ".git").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname = "vless-shopbot"\n')
    (root / "docker-compose.yml").write_text(V2_COMPOSE)
    for name in ("data_manager/database.py", "modules/xui_api.py", "__init__.py"):
        (root / "src/shop_bot" / name).parent.mkdir(parents=True, exist_ok=True)
        (root / "src/shop_bot" / name).write_text("# 2.x\n")


def checkout_3(root):
    (root / ".git").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname = "vless-shopbot"\n')
    (root / "src/shop_bot").mkdir(parents=True)
    (root / "src/shop_bot/__init__.py").write_text("")
    (root / ".env").write_text("APPLICATION_URL=https://shop.example.com\n")


def snapshot(root):
    """Every path under root with its type, mode and content hash."""
    if not root.exists():
        return None
    state = {}
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        state[str(path.relative_to(root))] = (info.st_mode, digest)
    return state


def run_installer(tmp_path, project=None, cwd=None, nginx=None):
    """nginx: text of a vless-shopbot.conf in sites-available, or None for no such file."""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    log = tmp_path / "commands.log"
    for name in STUBS:
        stub = stubs / name
        stub.write_text(f'#!/bin/bash\nprintf "{name} %s\\n" "$*" >>"{log}"\n')
        stub.chmod(0o755)
    nginx_dir = tmp_path / "nginx"
    (nginx_dir / "sites-available").mkdir(parents=True)
    if nginx is not None:
        (nginx_dir / "sites-available/vless-shopbot.conf").write_text(nginx)
    env = {
        "PATH": f"{stubs}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "LANG": "C.UTF-8",
        "NGINX_DIR": str(nginx_dir),
    }
    if project is not None:
        env["PROJECT_DIR"] = str(project)
    result = subprocess.run(
        ["bash", str(INSTALLER)],
        cwd=cwd or tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, log.read_text() if log.exists() else ""


def db_at_root(root):
    checkout_2x(root)
    legacy_db(root / "users.db")


def db_at_root_without_rows(root):
    (root / ".git").mkdir(parents=True)
    legacy_db(root / "users.db", rows=False)


def code_never_started(root):
    checkout_2x(root)


def db_copied_into_data(root):
    checkout_3(root)
    legacy_db(root / "data/users.db")


def db_only(root):
    root.mkdir()
    legacy_db(root / "users.db")


def v1_db_at_root(root):
    (root / ".git").mkdir(parents=True)
    v1_db(root / "users.db")


def v1_db_in_data(root):
    checkout_3(root)
    v1_db(root / "data/users.db")


def three_lost_its_database(root):
    """A 3.0.0 install without data/users.db; the only database left is the 2.x one at the root."""
    checkout_3(root)
    legacy_db(root / "users.db")
    (root / ".stores-initialized").touch()


def three_pulled_over_2x(root):
    """An older 3.0.0 installer pulled 3.0.0 code over 2.x and stopped before finishing."""
    checkout_3(root)
    legacy_db(root / "users.db")


LEGACY = [
    db_at_root,
    db_at_root_without_rows,
    code_never_started,
    db_copied_into_data,
    db_only,
    three_pulled_over_2x,
    v1_db_at_root,
    v1_db_in_data,
    three_lost_its_database,
]


@pytest.mark.parametrize("layout", LEGACY, ids=lambda f: f.__name__)
def test_installer_refuses_a_2x_folder_before_any_command_and_changes_nothing(tmp_path, layout):
    project = tmp_path / "vless-shopbot"
    layout(project)
    before = snapshot(project)
    result, commands = run_installer(tmp_path, project)
    assert result.returncode != 0
    assert REFUSAL in result.stderr.splitlines(), result.stderr
    assert commands == ""
    assert snapshot(project) == before


@pytest.mark.parametrize("where", ["checkout", "parent"])
def test_installer_finds_2x_where_the_2x_installer_put_it(tmp_path, where):
    """2.x installed into ./vless-shopbot; the 3.0.0 installer looks in $PWD and $PWD/vless-shopbot."""
    project = tmp_path / "home/vless-shopbot"
    db_at_root(project)
    before = snapshot(project)
    cwd = project if where == "checkout" else project.parent
    result, commands = run_installer(tmp_path, cwd=cwd)
    assert REFUSAL in result.stderr.splitlines(), result.stderr
    assert result.returncode != 0
    assert commands == ""
    assert snapshot(project) == before


def no_folder(root):
    pass


def empty_folder(root):
    root.mkdir()


def first_install_interrupted(root):
    """A fresh 3.0.0 install that failed before .stores-initialized."""
    checkout_3(root)
    v3_db(root / "data/users.db")


def three_installed(root):
    checkout_3(root)
    v3_db(root / "data/users.db")
    (root / ".stores-initialized").touch()


def three_installed_before_first_start(root):
    """A manual 3.0.0 deploy (README): .stores-initialized before the app created its database."""
    checkout_3(root)
    (root / ".stores-initialized").touch()


def three_imported_2x_earlier(root):
    """A release/v3.0.0 test install that an earlier build imported from 2.x: it keeps updating."""
    checkout_3(root)
    legacy_db(root / "users.db")
    v3_db(root / "data/users.db", archived_2x=True)
    (root / ".stores-initialized").touch()


@pytest.mark.skipif(AS_ROOT, reason="past the check the installer needs a sandbox")
@pytest.mark.parametrize(
    "layout",
    [
        no_folder,
        empty_folder,
        first_install_interrupted,
        three_installed,
        three_installed_before_first_start,
        three_imported_2x_earlier,
    ],
    ids=lambda f: f.__name__,
)
def test_installer_goes_on_for_a_3_0_0_or_empty_folder(tmp_path, layout):
    project = tmp_path / "vless-shopbot"
    layout(project)
    before = snapshot(project)
    result, commands = run_installer(tmp_path, project)
    assert REFUSAL not in result.stderr
    # The next step is the root check: as a regular user the run stops there, before any command.
    assert "Запустите установщик через sudo" in result.stderr
    assert commands == ""
    assert snapshot(project) == before


V2_NGINX = (
    "server {\n    listen 443 ssl;\n    location / { proxy_pass http://127.0.0.1:1488; }\n}\n"
)


def proxy_pending(root):
    """A fresh install that stopped before it set up the proxy."""
    checkout_3(root)
    (root / ".proxy-setup-pending").touch()


@pytest.mark.parametrize("layout", [no_folder, proxy_pending], ids=lambda f: f.__name__)
def test_a_fresh_install_next_to_2x_stops_on_its_nginx_config_before_any_write(tmp_path, layout):
    """2.x on the same server owns vless-shopbot.conf without the 3.0.0 marker."""
    project = tmp_path / "vless-shopbot"
    layout(project)
    before = snapshot(project)
    result, commands = run_installer(tmp_path, project, nginx=V2_NGINX)
    assert result.returncode != 0
    conf = tmp_path / "nginx/sites-available/vless-shopbot.conf"
    assert (
        f"Конфигурация Nginx {conf} принадлежит другой установке и требует ручной проверки."
        in result.stderr.splitlines()
    ), result.stderr
    assert commands == ""
    assert snapshot(project) == before
    assert conf.read_text() == V2_NGINX


@pytest.mark.skipif(AS_ROOT, reason="past the check the installer needs a sandbox")
@pytest.mark.parametrize(
    ("layout", "nginx"),
    [
        (no_folder, NGINX_MARKER + "\n" + V2_NGINX),
        (no_folder, None),
        (three_installed, V2_NGINX),
    ],
    ids=["fresh_own_config", "fresh_no_config", "update_keeps_its_proxy"],
)
def test_the_nginx_check_passes_its_own_config_and_updates(tmp_path, layout, nginx):
    project = tmp_path / "vless-shopbot"
    layout(project)
    result, commands = run_installer(tmp_path, project, nginx=nginx)
    assert "принадлежит другой установке" not in result.stderr
    assert "Запустите установщик через sudo" in result.stderr
    assert commands == ""
