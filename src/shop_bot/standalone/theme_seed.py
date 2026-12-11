"""The first `telegram_theme` setting: premium emoji and plain fallbacks of the bot's buttons.

Notifications read this setting for their icons (`NotificationService._notice_presentation`), so
standalone seeds it at start and adds icons that are missing, never overwriting the owner's.
From the bundled shipap bot (`Runtime._initialize_theme` with the fallbacks of
shipap's theme.py at cbcea3b), moved here in row 3.8 before that bot is removed.
"""

from vless_shopbot_infrastructure.db import Setting

FALLBACKS = {
    "catalog": "🛍",
    "subscriptions": "🗂",
    "profile": "👤",
    "help": "💬",
    "admin": "⚙️",
    "back": "⬅️",
    "bonuses": "🎁",
    "promo": "🏷",
    "history": "💳",
    "main": "🏠",
}
"""The old theme's plain emoji for the seeded names; any other name gets «🔹»."""

ALIASES = {
    "bonuses": "bonus",
    "promo": "bonus",
    "help": "help",
    "history": "stats",
    "main": "home",
    "admin_stats": "stats",
    "admin_referrals": "referrals",
}
"""Theme names that take the premium emoji of another button."""


def icons() -> dict[str, dict[str, str]]:
    """Every seeded icon: its premium emoji id and its plain fallback."""
    from shop_bot.bot.appearance import ICONS

    return {
        name: {
            "custom_emoji_id": ICONS[ALIASES.get(name, name)],
            "fallback": FALLBACKS.get(name, "🔹"),
        }
        for name in (*ICONS.keys(), *ALIASES.keys())
        if ALIASES.get(name, name) in ICONS
    }


def seed_theme(db) -> None:
    """Creates the setting, or adds the icons it lacks; the owner's icons and styles stay."""
    seeded = icons()
    with db.transaction() as session:
        setting = session.get(Setting, "telegram_theme")
        if setting is None:
            session.add(Setting(key="telegram_theme", value={"icons": seeded, "styles": {}}))
            return
        theme = setting.value if isinstance(setting.value, dict) else {}
        configured = theme.get("icons") if isinstance(theme.get("icons"), dict) else {}
        missing = {name: icon for name, icon in seeded.items() if name not in configured}
        if missing:
            setting.value = {**theme, "icons": {**configured, **missing}}
