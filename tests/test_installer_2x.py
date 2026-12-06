"""install.sh refuses a folder with a 2.x (3x-ui) install and leaves it untouched (owner, 7.12.2026).

v3.0.0 is a new project on Remnawave; nothing is imported from 2.x. The 2.x layout comes from tag
v2.1.3: the database is `users.db` at the project root (`/app/project/users.db` in its compose
file), its schema is tests/fixtures/legacy.sql (`xui_hosts`, `vpn_keys`, `plans`), and its code has
`src/shop_bot/data_manager/database.py` and `src/shop_bot/modules/xui_api.py`.

The installer runs for real under bash, with docker, git, apt and the other system commands
replaced by stubs that only log their call. The refusal must come before any of them.
"""

import hashlib
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from shop_bot.db.migrations import SCHEMA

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


def run_installer(tmp_path, project=None, cwd=None):
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    log = tmp_path / "commands.log"
    for name in STUBS:
        stub = stubs / name
        stub.write_text(f'#!/bin/bash\nprintf "{name} %s\\n" "$*" >>"{log}"\n')
        stub.chmod(0o755)
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C.UTF-8"}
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


def three_imported_2x_earlier(root):
    """A release/v3.0.0 test install that an earlier build imported from 2.x: it keeps updating."""
    checkout_3(root)
    legacy_db(root / "users.db")
    v3_db(root / "data/users.db", archived_2x=True)
    (root / ".stores-initialized").touch()


@pytest.mark.skipif(os.geteuid() == 0, reason="past the check the installer needs a sandbox")
@pytest.mark.parametrize(
    "layout",
    [
        no_folder,
        empty_folder,
        first_install_interrupted,
        three_installed,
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
