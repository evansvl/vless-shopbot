"""Read-only upgrade check, run before an installer stops an existing application."""

import sqlite3
from contextlib import closing
from pathlib import Path

from shop_bot.core.config import get_settings


def check(path):
    path = Path(path)
    if not path.exists() or path.stat().st_size == 0:
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for name in (
            "plans",
            "vpn_keys",
            "subscriptions",
            "payments",
            "transactions",
            "withdrawals",
            "notifications",
        ):
            if (
                name in tables
                and connection.execute('SELECT count(*) FROM "' + name + '"').fetchone()[0]
            ):
                raise ValueError(
                    "Existing commerce or notification history needs a reviewed import before activating the customer runtime; no source data was changed"
                )


def main():
    if get_settings().customer_runtime:
        check(get_settings().database_path)
        check("/legacy/users.db")


if __name__ == "__main__":
    main()
