"""Read-only database check, run before an installer stops an existing application.

install.sh already refuses a folder with a 2.x install before it touches anything; this check
looks at the database the application will open, from inside the container.
"""

import sqlite3
from contextlib import closing
from pathlib import Path

from shop_bot.core.config import get_settings

# Owner decision (7.12.2026): v3.0.0 is a new project on Remnawave, nothing is imported from 2.x.
LEGACY_2X = (
    "v3.0.0 — новая версия на Remnawave, обновление с 2.x (3x-ui) не поддерживается. "
    "Поставьте 3.0.0 в новую папку с новой базой. 2.x продолжит работать как есть."
)
# Tables only a 2.x (3x-ui) database has; a 3.0.0 database never creates them.
LEGACY_2X_TABLES = ("xui_hosts", "vpn_keys")
# History the SQLite runtime (CUSTOMER_RUNTIME=false) keeps; the customer runtime would not see it.
SQLITE_COMMERCE = (
    "plans",
    "subscriptions",
    "payments",
    "transactions",
    "withdrawals",
    "notifications",
)


def _open(path):
    path = Path(path)
    if not path.exists() or path.stat().st_size == 0:
        return None
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def _tables(connection):
    return {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def refuse_2x(path):
    if (opened := _open(path)) is None:
        return
    with opened as connection:
        if _tables(connection).intersection(LEGACY_2X_TABLES):
            raise ValueError(LEGACY_2X)


def check(path):
    refuse_2x(path)
    if (opened := _open(path)) is None:
        return
    with opened as connection:
        tables = _tables(connection)
        for name in SQLITE_COMMERCE:
            if (
                name in tables
                and connection.execute('SELECT count(*) FROM "' + name + '"').fetchone()[0]
            ):
                raise ValueError(
                    "Existing commerce or notification history needs a reviewed import before activating the customer runtime; no source data was changed"
                )


def main():
    settings = get_settings()
    # A 2.x database is refused in either runtime; SQLite history only matters to the customer one.
    (check if settings.customer_runtime else refuse_2x)(settings.database_path)


if __name__ == "__main__":
    main()
