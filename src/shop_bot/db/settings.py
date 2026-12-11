from shop_bot.core.config import get_settings
from shop_bot.db.session import connect

ENV_KEYS = {"telegram_bot_token", "admin_telegram_id", "remnawave_base_url", "remnawave_api_token"}
ENV_KEYS |= {"remnawave_webhook_secret"}
ENV_KEYS |= {
    "platega_merchant_id",
    "platega_secret",
    "platega_base_url",
    "cryptobot_token",
    "cryptobot_environment",
    "heleket_merchant_id",
    "heleket_api_key",
}


def get_setting(key):
    if key in ENV_KEYS:
        value = getattr(get_settings(), key)
        if hasattr(value, "get_secret_value"):
            value = value.get_secret_value()
        if value:
            return value
    from shop_bot.port.context import current

    if runtime := current():
        return runtime.configuration.get(key)
    with connect() as conn:
        row = conn.execute("SELECT value FROM bot_settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else None


def get_all_settings():
    from shop_bot.port.context import current

    if runtime := current():
        values = runtime.configuration.all()
    else:
        with connect() as conn:
            values = dict(conn.execute("SELECT key,value FROM bot_settings"))
    for key in ENV_KEYS:
        value = getattr(get_settings(), key)
        if hasattr(value, "get_secret_value"):
            value = value.get_secret_value()
        if value:
            values[key] = value
    return values


def update_setting(key, value):
    from shop_bot.port.context import current

    if runtime := current():
        return runtime.configuration.update({key: value})
    with connect() as conn:
        conn.execute(
            "INSERT INTO bot_settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def update_settings(values):
    from shop_bot.port.context import current

    if runtime := current():
        return runtime.configuration.update(values)
    with connect(immediate=True) as conn:
        conn.executemany(
            "INSERT INTO bot_settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            values.items(),
        )


def delete_setting(key):
    from shop_bot.port.context import current

    if runtime := current():
        from vless_shopbot_infrastructure.db import Setting

        with runtime.db.transaction() as session:
            row = session.get(Setting, "site:" + key)
            if row:
                session.delete(row)
        return
    with connect() as conn:
        conn.execute("DELETE FROM bot_settings WHERE key=?", (key,))
