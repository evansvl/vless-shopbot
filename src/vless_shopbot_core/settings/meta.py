"""Form hints of the settings schema and the walk over its leaf fields (plan 5.2, 5.4, 5.5).

Every leaf field of the schema carries `json_schema_extra={"ui": {...}}` built by `ui()`. The hints
stay JSON-serialisable, so the JSON Schema export (plan row 4.3) carries them as well. `leaves()`
flattens a model into dotted paths with the parsed hints, the widget kind and static choices.
"""

from __future__ import annotations

import types
import typing
from dataclasses import asdict, dataclass
from decimal import Decimal
from functools import cache
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, SecretStr
from pydantic.fields import FieldInfo

Widget = Literal[
    "text",
    "textarea",
    "url",
    "secret",
    "toggle",
    "number",
    "decimal",
    "money",
    "list",
    "select",
    "multiselect",
    "map",
    "readonly",
]
# Where a field is shown: both modes, only the standalone install, only the hosted cabinet.
Modes = Literal["both", "standalone", "hosted"]
Mode = Literal["standalone", "hosted"]
# Where hosted stores a setting: per bot (`bots.settings`) or per team (`teams`, spec 8.4).
Scope = Literal["bot", "team"]
Section = Literal["shop", "install"]


@dataclass(frozen=True)
class Group:
    id: str
    title: str
    section: Section


# Form groups in screen order (plan 5.4): shop settings first, then the standalone install.
GROUPS: tuple[Group, ...] = (
    Group("brand_support", "Название и поддержка", "shop"),
    Group("channel", "Канал", "shop"),
    Group("instructions", "Инструкции", "shop"),
    Group("trial", "Пробный период", "shop"),
    Group("payments", "Оплата", "shop"),
    Group("balance", "Основной баланс", "shop"),
    Group("reminders", "Напоминания", "shop"),
    Group("referrals", "Рефералы", "shop"),
    Group("withdrawal", "Вывод вознаграждения", "shop"),
    Group("menu", "Меню", "shop"),
    Group("documents", "Документы", "shop"),
    Group("texts", "Тексты бота", "shop"),
    Group("appearance", "Оформление", "shop"),
    Group("telegram", "Бот в Telegram", "install"),
    Group("panel", "Панель Remnawave", "install"),
    Group("merchant", "Ключи провайдеров", "install"),
    Group("support_bot", "Бот поддержки", "install"),
    Group("web_login", "Вход в панель", "install"),
    Group("maintenance", "Техработы", "install"),
)
GROUP_IDS = frozenset(group.id for group in GROUPS)

# Human labels of fixed choices (Literal values) shown by select and multiselect widgets.
CHOICE_LABELS: dict[str, str] = {
    "sbp": "СБП по номеру телефона",
    "card": "Банковская карта",
    "usdt_trc20": "USDT TRC20",
    "ton": "TON",
    "webhook": "Вебхук",
    "polling": "Опрос Telegram",
    "mainnet": "Основная сеть (mainnet)",
    "testnet": "Тестовая сеть (testnet)",
}


@dataclass(frozen=True)
class Ui:
    """Form hints of one leaf field."""

    label: str
    group: str
    order: int
    help: str = ""
    widget: Widget | None = None  # None: inferred from the field type
    modes: Modes = "both"
    step: str | None = None  # setup wizard step id (plan 5.3)
    capability: str | None = None  # hidden when the implementation lacks it (models.CAPABILITIES)
    env: str | None = None  # env variable that may lock the field (standalone)
    required: bool = False  # needed before the bot can sell; the schema itself accepts empty
    readonly: bool = False
    scope: Scope = "bot"


def ui(
    label: str,
    group: str,
    order: int,
    help: str = "",
    *,
    widget: Widget | None = None,
    modes: Modes = "both",
    step: str | None = None,
    capability: str | None = None,
    env: str | None = None,
    required: bool = False,
    readonly: bool = False,
    scope: Scope = "bot",
) -> dict[str, object]:
    """`json_schema_extra` for a leaf field."""
    hints = Ui(
        label, group, order, help, widget, modes, step, capability, env, required, readonly, scope
    )
    return {"ui": {key: value for key, value in asdict(hints).items() if value not in (None, "")}}


@dataclass(frozen=True)
class Choice:
    value: str
    label: str


@dataclass(frozen=True)
class Leaf:
    """A leaf field of the schema with its dotted path, parsed hints and widget kind."""

    path: str
    ui: Ui
    widget: Widget
    secret: bool
    choices: tuple[Choice, ...]

    def shown_in(self, mode: Mode) -> bool:
        return self.ui.modes in ("both", mode)


def _strip_none(annotation: object) -> object:
    if isinstance(annotation, types.UnionType) or typing.get_origin(annotation) is typing.Union:
        args = [arg for arg in typing.get_args(annotation) if arg is not type(None)]
        if len(args) == 1:
            return args[0]
    return annotation


def _is_model(annotation: object) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _literal_values(annotation: object) -> tuple[str, ...]:
    if typing.get_origin(annotation) is Literal:
        return tuple(str(arg) for arg in typing.get_args(annotation))
    return ()


def _infer(annotation: object) -> tuple[Widget, tuple[str, ...]]:
    origin = typing.get_origin(annotation)
    if annotation is SecretStr:
        return "secret", ()
    if annotation is bool:
        return "toggle", ()
    if annotation is int:
        return "number", ()
    if annotation is Decimal:
        return "decimal", ()
    if origin is Literal:
        return "select", _literal_values(annotation)
    if origin is list:
        (item,) = typing.get_args(annotation) or (str,)
        values = _literal_values(_strip_none(item))
        return ("multiselect", values) if values else ("list", ())
    if origin is dict:
        return "map", ()
    if annotation in (str, UUID):
        return "text", ()
    raise TypeError(f"no widget for {annotation!r}")


def _leaf(path: str, info: FieldInfo, annotation: object) -> Leaf | None:
    extra = info.json_schema_extra
    if not isinstance(extra, dict) or "ui" not in extra:
        return None  # hidden service field, e.g. the schema version
    hints = Ui(**extra["ui"])
    widget, values = _infer(annotation)
    secret = widget == "secret"
    if hints.widget is not None:
        widget = hints.widget
    choices = tuple(Choice(value, CHOICE_LABELS.get(value, value)) for value in values)
    return Leaf(path, hints, widget, secret, choices)


@cache
def leaves(model: type[BaseModel]) -> tuple[Leaf, ...]:
    """Leaf fields of `model` in declaration order, nested models flattened into dotted paths."""
    found: list[Leaf] = []

    def walk(current: type[BaseModel], prefix: str) -> None:
        for name, info in current.model_fields.items():
            annotation = _strip_none(info.annotation)
            path = f"{prefix}{name}"
            if _is_model(annotation):
                walk(annotation, path + ".")
            elif (leaf := _leaf(path, info, annotation)) is not None:
                found.append(leaf)

    walk(model, "")
    return tuple(found)


def leaf_map(model: type[BaseModel]) -> dict[str, Leaf]:
    return {leaf.path: leaf for leaf in leaves(model)}
