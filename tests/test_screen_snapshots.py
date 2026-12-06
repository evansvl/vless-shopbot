"""Snapshots of the customer screens of BotApplication (stage 0 before splitting the adapter).

Every scenario drives the real aiogram Dispatcher with synthetic data and compares what the bot
sends (HTML text and inline keyboard) with tests/snapshots/<scenario>.json.
Update the files with SNAPSHOT_UPDATE=1, see tests/snapshots/README.md.
"""

import asyncio
import difflib
import json
import os
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, EditMessageText, GetMe, SendMessage, SendPhoto
from aiogram.types import User
from port_reference.test_dispatcher import FakeCommerce, callback_update, message_update
from port_reference.test_presentation import TOKEN, FakeSession

import sunrise_bot.dates
from shop_bot.standalone.safety import BotSafety
from sunrise_bot.adapter import BotApplication
from sunrise_infrastructure.instance_config import InstanceConfig
from sunrise_infrastructure.service_content import help_center

SNAPSHOTS = Path(__file__).parent / "snapshots"
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
BOT_ID = 700001
UID = 101
AID = "9223372036854775700"
LIMITED_SID = "9007199254740997"
SECOND_SID = "9007199254740998"
SUPPORT_URL = "https://support.example.test/"

METHODS = [
    {"id": "card", "label": "Банковская карта", "discount_percent": "0", "available": True},
    {"id": "crypto", "label": "Криптовалюта", "discount_percent": "5", "available": True},
    {
        "id": "xrocket",
        "label": "xRocket",
        "discount_percent": "0",
        "available": False,
        "unavailable_reason": "Временно недоступен",
    },
    {"id": "telegram_stars", "label": "Telegram Stars", "discount_percent": "0", "available": True},
]

PERIODS = [
    {"days": 30, "months": 1, "discount_percent": "0", "price": "99.00"},
    {"days": 90, "months": 3, "discount_percent": "10", "price": "267.30"},
    {"days": 180, "months": 6, "discount_percent": "15", "price": "504.90"},
    {"days": 365, "months": 12, "discount_percent": "20", "price": "950.40"},
]


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


class SnapshotSession(FakeSession):
    """FakeSession that also answers getMe for the referral link."""

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetMe):
            self.calls.append(method)
            return User(
                id=BOT_ID, is_bot=True, first_name="Example VPN", username="example_vpn_bot"
            )
        return await super().make_request(bot, method, timeout)


class SnapshotCommerce(FakeCommerce):
    def __init__(self, settings):
        super().__init__()
        self.settings = settings
        self.trial_enabled = False
        self.sales_closed = False
        self.promo = None
        self.last_method = None
        self.subscriptions = [
            {
                "id": LIMITED_SID,
                "product_id": "standard",
                "name": "Стандартный",
                "status": "active",
                "expires_at": "2027-01-15T12:00:00Z",
                "devices_limit": 3,
                "panel_device_limit": 3,
                "version": 1,
                "connection_url": "https://vpn.example.test/sub/synthetic-limited",
                "devices": [],
                "segments": [],
                "recurring": None,
                "traffic_bytes": 5368709120,
                "traffic_limit_bytes": 107374182400,
                "observed_at": "2026-12-01T08:30:00Z",
                "panel_sync_state": "fresh",
            },
            {
                "id": SECOND_SID,
                "product_id": "universal",
                "name": "Для семьи",
                "status": "active",
                "expires_at": "2026-12-04T12:00:00Z",
                "devices_limit": 0,
                "version": 1,
                "connection_url": "https://vpn.example.test/sub/synthetic-family",
                "devices": [],
                "segments": [],
                "recurring": {"status": "active"},
            },
        ]

    def catalog(self):
        value = super().catalog()
        value["content"] = {
            "help_center": help_center(
                self.settings,
                {
                    "messages": {
                        "about_text": "Example VPN: синтетический сервис для снимков экранов.",
                        "support_text": "Пишите в поддержку Example VPN, ответим в течение дня.",
                    }
                },
            )
        }
        for product in value["products"]:
            product["periods"] = deepcopy(PERIODS)
            product["available"] = not self.sales_closed
        value["periods"] = deepcopy(PERIODS[:1])
        value["payment_methods"] = deepcopy(METHODS)
        value["trial_enabled"] = self.trial_enabled
        return value

    def quote(self, account_id, **kwargs):
        value = super().quote(account_id, **kwargs)
        method = next((m for m in METHODS if m["id"] == kwargs.get("payment_method")), None)
        self.last_method = method
        if method:
            value["payment_method"] = deepcopy(method)
            value["payment_method_discount_amount"] = "0.00"
        return value

    def create_order(self, account_id, quote_id, idempotency_key, source):
        order = {
            "id": "o1",
            "status": "awaiting_payment",
            "total": "75.00",
            "currency": "RUB",
            "checkout_url": "https://pay.example.test/o1",
            "payment_expires_at": "2026-12-01T10:00:00Z",
            "environment": "sandbox",
        }
        if self.last_method and self.last_method["id"] == "telegram_stars":
            order |= {
                "checkout_url": None,
                "payment_expires_at": None,
                "payment_method": {"id": "telegram_stars"},
                "provider_amount": 50,
            }
        self.orders.setdefault(idempotency_key, order)
        return self.orders[idempotency_key]

    def trial(self, account_id):
        self.calls.append(("trial", str(account_id)))
        self.subscriptions.append(
            {
                "id": "9007199254740999",
                "product_id": "standard",
                "name": "Пробный период",
                "status": "active",
                "expires_at": "2026-12-04T09:00:00Z",
                "devices_limit": 1,
                "version": 1,
                "connection_url": "https://vpn.example.test/sub/synthetic-trial",
                "devices": [],
                "segments": [],
                "recurring": None,
            }
        )

    def active_promo(self, account_id):
        return deepcopy(self.promo)

    def activate_promo(self, account_id, code):
        self.promo = {"code": code, "reward_type": "percent", "percent": "10", "available": True}

    def referral_info(self, account_id):
        return {
            "reward_percent": "10",
            "invited_count": 2,
            "rewarded_amount": "40.00",
            "currency": "RUB",
            "referral_code": "ref_101",
            "enrollment_available": True,
        }


class PanelOperations:
    def __init__(self):
        self.unlink_blocked = False
        self.devices = [
            {"id": "d1", "name": "Телефон", "generation": 1, "revoked": False},
            {"id": "d2", "name": "Ноутбук", "generation": 2, "revoked": False},
        ]

    def inventory(self, aid, sid, refresh=False):
        return {
            "subscription_id": sid,
            "source": "remnawave",
            "error": None,
            "observed_at": "2026-12-01T08:30:00Z",
            "traffic_bytes": 5368709120,
            "devices": deepcopy(self.devices),
        }

    def revoke_devices(self, aid, sid, ids, key, confirmed=False, **kwargs):
        if self.unlink_blocked:
            from sunrise_core.errors import DomainError

            raise DomainError(
                "device_unlink_blocked",
                "Отвязка устройств ограничена владельцем. Обратитесь в поддержку.",
                403,
            )
        for device in self.devices:
            if device["id"] in ids:
                device["revoked"] = True
        return {"status": "revoke_pending", "device_ids": ids}

    def rotate_credentials(self, aid, sid, key, confirmed=False):
        return {"status": "rotate_pending"}


def build_app():
    instance = InstanceConfig(
        app_name="Example VPN",
        telegram_bot_username="example_vpn_bot",
        support_url=SUPPORT_URL,
    )
    settings = SimpleNamespace(
        instance=instance, admin_email_allowlist=[], support_url=SUPPORT_URL, dashboard_url=None
    )
    commerce, session = SnapshotCommerce(settings), SnapshotSession()
    app = BotApplication(
        Bot(TOKEN, session=session),
        commerce,
        BotSafety(frozenset({str(BOT_ID)}), frozenset({str(UID)})),
        accounts=SimpleNamespace(settings=settings),
        customer_operations=PanelOperations(),
        instance=instance,
    )
    return app, commerce, session


RANDOM_FIELDS = {"key"}


def normalize(value):
    """Menu payload with sorted keys; random idempotency keys become a placeholder."""
    if isinstance(value, dict):
        return {
            key: "<random>" if key in RANDOM_FIELDS else normalize(value[key])
            for key in sorted(value)
        }
    if isinstance(value, (list, tuple)):
        return [normalize(item) for item in value]
    return value


def keyboard(app, markup, tokens):
    if markup is None:
        return None
    rows = []
    for row in markup.inline_keyboard:
        cells = []
        for button in row:
            cell = {"text": button.text}
            if button.callback_data is not None:
                item = app.actions.get(button.callback_data)
                if item is not None:
                    token = tokens.setdefault(button.callback_data, f"<token {len(tokens) + 1}>")
                    cell["callback"] = f"{item.action} {token}"
                    cell["data"] = normalize(item.data)
                else:
                    cell["callback"] = button.callback_data
            elif button.url is not None:
                cell["url"] = button.url
            elif button.copy_text is not None:
                cell["copy_text"] = button.copy_text.text
            elif button.web_app is not None:
                cell["web_app"] = button.web_app.url
            if button.style:
                cell["style"] = button.style
            if button.icon_custom_emoji_id:
                cell["icon_custom_emoji_id"] = button.icon_custom_emoji_id
            cells.append(cell)
        rows.append(cells)
    return rows


def record(app, method, tokens):
    if isinstance(method, (SendMessage, EditMessageText)):
        return {
            "method": "edit" if isinstance(method, EditMessageText) else "send",
            "parse_mode": method.parse_mode,
            "text": method.text,
            "keyboard": keyboard(app, method.reply_markup, tokens),
        }
    if isinstance(method, SendPhoto):
        return {
            "method": "photo",
            "filename": method.photo.filename,
            "caption": method.caption,
            "keyboard": keyboard(app, method.reply_markup, tokens),
        }
    if isinstance(method, AnswerCallbackQuery):
        return {"method": "answer_callback", "text": method.text}
    if isinstance(method, GetMe):
        return {"method": "get_me"}
    return {"method": type(method).__name__}


def find_token(session, label, *, last_screen=True):
    """Callback of the button with this label: on the last keyboard, or on any earlier one."""
    for call in reversed(session.calls):
        markup = getattr(call, "reply_markup", None)
        if markup is None:
            continue
        for row in markup.inline_keyboard:
            for button in row:
                if label in button.text and button.callback_data:
                    return button.callback_data
        if last_screen:
            raise AssertionError(f"Кнопка «{label}» не найдена на последнем экране")
    raise AssertionError(f"Кнопка «{label}» не найдена")


async def play(steps, prepare=None, *, errors=False):
    """Steps: send text, press a button on the last screen, repeat a tap on an older button,
    send raw callback data, or do something on the fake services between updates."""
    app, commerce, session = build_app()
    if prepare:
        prepare(app, commerce)
    tokens = {}
    recorded = []
    for kind, value in steps:
        if kind == "do":
            value(app, commerce)
            recorded.append({"step": f"do: {value.__name__}", "calls": []})
            continue
        start = len(session.calls)
        if kind == "send":
            update = message_update(uid=UID, text=value)
        elif kind == "press":
            update = callback_update(find_token(session, value), uid=UID)
        elif kind == "repeat":
            update = callback_update(find_token(session, value, last_screen=False), uid=UID)
        else:
            update = callback_update(value, uid=UID)
        await app.dispatcher.feed_update(app.bot, update)
        calls = [record(app, method, tokens) for method in session.calls[start:]]
        if not errors:
            for call in calls:
                assert "Действие не выполнено" not in (call.get("text") or ""), call["text"]
        recorded.append({"step": f"{kind}: {value}", "calls": calls})
    return recorded


def no_subscriptions(app, commerce):
    commerce.subscriptions = []


def with_trial(app, commerce):
    commerce.trial_enabled = True


def trial_only(app, commerce):
    commerce.subscriptions = []
    commerce.trial_enabled = True


def legal_pending(app, commerce):
    commerce.accepted = False


def sales_closed(app, commerce):
    commerce.subscriptions = []
    commerce.sales_closed = True


def unlink_blocked(app, commerce):
    app.customer_operations.unlink_blocked = True


def mark_order_paid(app, commerce):
    for order in commerce.orders.values():
        order |= {
            "status": "paid",
            "provisioning_status": "ready",
            "subscription_id": LIMITED_SID,
            "checkout_url": None,
        }


CHECKOUT = [
    ("send", "/start"),
    ("press", "Каталог"),
    ("press", "Стандартный"),
    ("press", "1 месяц"),
    ("press", "Без бонусов"),
]

# name: (prepare, steps, error screens expected)
SCENARIOS = {
    "start_legal": (legal_pending, [("send", "/start"), ("press", "Принять")], False),
    "main_menu": (None, [("send", "/start")], False),
    "main_menu_trial": (with_trial, [("send", "/start")], False),
    # Records the current error: adapter.py calls execute("subscriptions") without `token`.
    "trial": (trial_only, [("send", "/start"), ("press", "Пробный период")], False),
    "catalog": (
        no_subscriptions,
        [("send", "/start"), ("press", "Каталог"), ("press", "Стандартный")],
        False,
    ),
    "catalog_closed": (sales_closed, [("send", "/start"), ("press", "Каталог")], False),
    "checkout": (
        no_subscriptions,
        [*CHECKOUT, ("press", "Банковская карта"), ("press", "Создать заказ")],
        False,
    ),
    "checkout_paid": (
        no_subscriptions,
        [
            *CHECKOUT,
            ("press", "Банковская карта"),
            ("press", "Создать заказ"),
            ("do", mark_order_paid),
            ("repeat", "Создать заказ"),
        ],
        False,
    ),
    "checkout_stars": (
        no_subscriptions,
        [*CHECKOUT, ("press", "Telegram Stars"), ("press", "Создать заказ")],
        False,
    ),
    "subscriptions": (
        None,
        [
            ("send", "/start"),
            ("press", "Подписки"),
            ("press", "Стандартный"),
            ("press", "Подключить подписку"),
            ("press", "QR-код подключения"),
        ],
        False,
    ),
    "devices": (
        None,
        [
            ("send", "/subscriptions"),
            ("press", "Стандартный"),
            ("press", "Устройства"),
            ("press", "Отключить: Телефон"),
            ("press", "Подтвердить отключение"),
            ("press", "Обновить статус"),
            ("press", "Перевыпустить ссылку"),
            ("press", "Подтвердить перевыпуск"),
            ("press", "Обновить статус"),
        ],
        False,
    ),
    "devices_unlink_blocked": (
        unlink_blocked,
        [
            ("send", "/subscriptions"),
            ("press", "Стандартный"),
            ("press", "Устройства"),
            ("press", "Отключить: Телефон"),
            ("press", "Подтвердить отключение"),
        ],
        True,
    ),
    "renewal_reminder": (None, [("callback", "notice:renew:" + LIMITED_SID)], False),
    "profile": (None, [("send", "/start"), ("press", "Профиль")], False),
    "bonuses_referral": (
        None,
        [("send", "/start"), ("press", "Бонусы"), ("press", "Реферальная система")],
        False,
    ),
    "promo": (
        None,
        [
            ("send", "/start"),
            ("press", "Промокод"),
            ("send", "WELCOME10"),
            ("press", "Главное меню"),
        ],
        False,
    ),
    "help": (
        None,
        [
            ("send", "/start"),
            ("press", "FAQ"),
            ("press", "Промокоды и скидки"),
            ("press", "Назад"),
            ("press", "О проекте"),
            ("press", "Назад"),
            ("press", "Поддержка"),
        ],
        False,
    ),
    "stale_menu": (None, [("callback", "s:expired")], False),
}


def dump(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


@pytest.fixture(autouse=True)
def frozen_clock(monkeypatch):
    monkeypatch.setattr(sunrise_bot.dates, "datetime", FrozenDateTime)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_customer_screen_snapshot(name):
    prepare, steps, errors = SCENARIOS[name]
    actual = dump({"scenario": name, "steps": asyncio.run(play(steps, prepare, errors=errors))})
    path = SNAPSHOTS / f"{name}.json"
    if os.environ.get("SNAPSHOT_UPDATE") == "1":
        path.write_text(actual, encoding="utf-8", newline="\n")
        return
    if not path.exists():
        pytest.fail(f"Нет снимка {path.name}. Запишите его: SNAPSHOT_UPDATE=1 pytest {__file__}")
    expected = path.read_text(encoding="utf-8")
    if actual != expected:
        diff = "".join(
            difflib.unified_diff(
                expected.splitlines(keepends=True),
                actual.splitlines(keepends=True),
                f"snapshots/{name}.json (сохранённый)",
                f"snapshots/{name}.json (текущий)",
            )
        )
        pytest.fail(
            f"Экран сценария {name} изменился. Если изменение намеренное, обновите снимок "
            f"(SNAPSHOT_UPDATE=1, см. tests/snapshots/README.md).\n{diff}",
            pytrace=False,
        )
