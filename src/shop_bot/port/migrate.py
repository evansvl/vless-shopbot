"""Upgrade the PostgreSQL store without touching the existing SQLite database."""

import logging

from sqlalchemy import create_engine

from shop_bot.port.stores import StoreSettings
from vless_shopbot_infrastructure.migrations import upgrade


def main():
    engine = create_engine(StoreSettings().postgres_url(), hide_parameters=True)
    try:
        upgrade(engine)
    except Exception as exc:
        # Driver messages can contain connection details and SQL parameters.
        logging.error("operation=postgres_migrate error_type=%s", type(exc).__name__)
        raise SystemExit(1) from None
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
