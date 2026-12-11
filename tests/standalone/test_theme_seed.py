"""The `telegram_theme` seed of standalone (shop_bot.standalone.theme_seed, row 3.8).

OLD is what `Runtime._initialize_theme` seeded at 3474804, before the old bot's theme module
went away: the seed must keep giving notifications the same icons.
"""

from contextlib import contextmanager
from types import SimpleNamespace

from shop_bot.standalone.theme_seed import icons, seed_theme

OLD = {
    "catalog": ("5983399041197675256", "🛍"),
    "subscriptions": ("5875462364110787088", "🗂"),
    "profile": ("5771887475421090729", "👤"),
    "bonus": ("6032937473162614352", "🔹"),
    "stats": ("5967548335542767952", "🔹"),
    "help": ("5886666250158870040", "💬"),
    "admin": ("5877260593903177342", "⚙️"),
    "referrals": ("5915556996215476302", "🔹"),
    "back": ("5875082500023258804", "⬅️"),
    "home": ("5967822972931542886", "🔹"),
    "next": ("6005807101056651268", "🔹"),
    "bonuses": ("6032937473162614352", "🎁"),
    "promo": ("6032937473162614352", "🏷"),
    "history": ("5967548335542767952", "💳"),
    "main": ("5967822972931542886", "🏠"),
    "admin_stats": ("5967548335542767952", "🔹"),
    "admin_referrals": ("5915556996215476302", "🔹"),
}


class Session:
    def __init__(self, rows):
        self.rows = rows

    def get(self, model, key):
        return self.rows.get(key)

    def add(self, row):
        self.rows[row.key] = row


def database(value=None):
    rows = (
        {}
        if value is None
        else {"telegram_theme": SimpleNamespace(key="telegram_theme", value=value)}
    )

    @contextmanager
    def transaction():
        yield Session(rows)

    return SimpleNamespace(transaction=transaction, rows=rows)


def expected():
    return {
        name: {"custom_emoji_id": emoji, "fallback": plain} for name, (emoji, plain) in OLD.items()
    }


def test_the_seeded_icons_are_the_old_ones():
    assert icons() == expected()


def test_an_empty_installation_gets_every_icon_and_no_styles():
    db = database()
    seed_theme(db)
    assert db.rows["telegram_theme"].value == {"icons": expected(), "styles": {}}


def test_the_owners_icons_and_styles_stay_and_missing_icons_are_added():
    db = database({"styles": {"promo": "success"}, "icons": {"promo": {"fallback": "custom"}}})
    seed_theme(db)
    theme = db.rows["telegram_theme"].value
    assert theme["styles"] == {"promo": "success"}
    assert theme["icons"]["promo"] == {"fallback": "custom"}
    assert theme["icons"] == {**expected(), "promo": {"fallback": "custom"}}


def test_a_broken_setting_gets_the_icons_back():
    db = database(["not", "a", "theme"])
    seed_theme(db)
    assert db.rows["telegram_theme"].value == {"icons": expected()}


def test_a_complete_theme_is_left_as_it_is():
    complete = {"icons": expected(), "styles": {"main": "primary"}}
    db = database(complete)
    seed_theme(db)
    assert db.rows["telegram_theme"].value is complete
